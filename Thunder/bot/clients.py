"""Start MULTI_TOKEN clients and distribute workload."""

import asyncio
import inspect
import sys
from functools import partial
from typing import NamedTuple

from pyrogram import Client

from Thunder.bot import (
    StreamBot,
    cleanup_registry,
    client_bot_ids,
    client_keys,
    multi_clients,
    work_loads,
)
from Thunder.utils.config_parser import TokenParser
from Thunder.utils.flood_wait import DEFAULT_MAX_FLOOD_WAIT_SECONDS, FLOOD_WAIT_ERRORS, with_flood_retry
from Thunder.utils.logger import logger
from Thunder.utils.messages import MSG_SECONDARY_CLIENT_START_FAILED
from Thunder.utils.preflight import (
    FAIL,
    WARN,
    check_secondary_client,
    classify_auth_error,
    token_bot_id,
)
from Thunder.utils.task_utils import cancel_and_join
from Thunder.vars import Var


def _client_active(client) -> bool:
    return bool(getattr(client, "is_initialized", False) or getattr(client, "is_connected", False))


def _client_has_open_storage(client) -> bool:
    storage = getattr(client, "storage", None)
    return getattr(storage, "conn", None) is not None


async def close_client_storage(client) -> None:
    storage = getattr(client, "storage", None)
    close_storage = getattr(storage, "close", None) if storage is not None else None
    if getattr(storage, "conn", None) is not None and callable(close_storage):
        result = close_storage()
        if inspect.isawaitable(result):
            await result


def _remove_routing(client_id: int) -> None:
    multi_clients.pop(client_id, None)
    work_loads.pop(client_id, None)
    client_keys.pop(client_id, None)
    client_bot_ids.pop(client_id, None)
    Var.MULTI_CLIENT = len(multi_clients) > 1
    # Lazy lookup avoids importing the server stack for bot-only runs.
    stream_routes = sys.modules.get("Thunder.server.stream_routes")
    if stream_routes is not None:
        stream_routes.forget_client(client_id)


def _retain_for_cleanup(client_id: int, client) -> None:
    if _client_active(client) or _client_has_open_storage(client):
        cleanup_registry[client_id] = client
    else:
        cleanup_registry.pop(client_id, None)


def _abandon_client(client_id: int, client) -> None:
    _remove_routing(client_id)
    if client is not None:
        _retain_for_cleanup(client_id, client)


def _cancellation_requested() -> bool:
    task = asyncio.current_task()
    return task is not None and task.cancelling() > 0


def _log_unexpected_cancellation(client_id: int, stage: str, exc: asyncio.CancelledError) -> None:
    logger.error(f"Client {client_id} {stage} was cancelled unexpectedly", exc_info=exc)


def _unexpected_cancellation(client_id: int, stage: str, exc: asyncio.CancelledError) -> RuntimeError:
    _log_unexpected_cancellation(client_id, stage, exc)
    error = RuntimeError(f"Client {client_id} {stage} was cancelled unexpectedly")
    error.__cause__ = exc
    return error


async def _stop_client_storage(client_id: int, client) -> None:
    if not _client_has_open_storage(client):
        return
    try:
        await close_client_storage(client)
    except asyncio.CancelledError as exc:
        if _cancellation_requested():
            raise
        _log_unexpected_cancellation(client_id, "storage cleanup", exc)
    except Exception as e:
        logger.error(f"Error closing storage for client {client_id}: {e}", exc_info=True)


async def _close_failed_client(client_id: int, client) -> None:
    try:
        for guard, action, stage, label in (
            (
                _client_active,
                lambda: with_flood_retry(lambda: client.stop(), max_wait=DEFAULT_MAX_FLOOD_WAIT_SECONDS),
                "stop",
                "stopping",
            ),
            (_client_has_open_storage, lambda: close_client_storage(client), "storage", "closing storage for"),
        ):
            if not guard(client):
                continue
            try:
                await action()
            except (KeyboardInterrupt, SystemExit):
                raise
            except asyncio.CancelledError as exc:
                if _cancellation_requested():
                    raise
                _log_unexpected_cancellation(client_id, stage, exc)
            except Exception as exc:
                logger.error(f"Error {label} failed client {client_id}: {exc}", exc_info=True)
    finally:
        _abandon_client(client_id, client)


async def _cleanup_one_client(client_id: int, client) -> None:
    # Cancelled starts may leave connected clients or open in-memory SQLite threads.
    interrupted_attempts = 0
    fatal_interrupt: KeyboardInterrupt | None = None
    if _client_active(client):
        for _attempt in range(2):
            try:
                await with_flood_retry(
                    partial(client.stop),
                    max_wait=DEFAULT_MAX_FLOOD_WAIT_SECONDS,
                )
            except asyncio.CancelledError:
                task = asyncio.current_task()
                if task is not None and task.cancelling():
                    raise
                logger.warning("Client cleanup was interrupted; continuing")
                break
            except FLOOD_WAIT_ERRORS as e:
                logger.error(f"Error stopping client {client_id}: {e}", exc_info=True)
                break
            except KeyboardInterrupt as e:
                interrupted_attempts += 1
                if interrupted_attempts >= 2:
                    fatal_interrupt = e
                else:
                    logger.warning("Client cleanup was interrupted; retrying if still connected")
            except Exception as e:
                logger.error(f"Error stopping client {client_id}: {e}", exc_info=True)
            if not _client_active(client):
                break
        else:
            if _client_active(client):
                logger.error(f"Client {client_id} remained active after stop retries")
    await _stop_client_storage(client_id, client)
    if not _client_active(client):
        _abandon_client(client_id, client)
    if fatal_interrupt is not None:
        raise fatal_interrupt


async def cleanup_clients():
    seen: set[int] = set()
    entries: list[tuple[int, object]] = []
    for source in (multi_clients, cleanup_registry):
        for client_id, client in list(source.items()):
            if id(client) in seen:
                continue
            seen.add(id(client))
            entries.append((client_id, client))
    if not entries:
        return
    tasks = [
        asyncio.create_task(
            _cleanup_one_client(client_id, client),
            name=f"cleanup_client_{client_id}",
        )
        for client_id, client in entries
    ]
    try:
        results = await asyncio.gather(*tasks, return_exceptions=True)
    except asyncio.CancelledError:
        await cancel_and_join(tasks, reraise_cancel=True)
        raise
    first_error: BaseException | None = None
    for outcome in results:
        if isinstance(outcome, BaseException):
            if first_error is None:
                first_error = outcome
            else:
                logger.error(f"Additional client cleanup error: {outcome}", exc_info=outcome)
    if first_error is not None:
        raise first_error


async def cleanup_abandoned_clients() -> None:
    """Close retained failed clients without stopping published ones."""
    for client_id, client in list(cleanup_registry.items()):
        if multi_clients.get(client_id) is client:
            cleanup_registry.pop(client_id, None)
            continue
        await _close_failed_client(client_id, client)


class _StartupOutcome(NamedTuple):
    client: Client | None
    start_error: Exception | None
    check_results: list[tuple[str, str]] | None
    check_error: Exception | None
    fatal_error: BaseException | None = None


def _publish_client(client_id: int, client: Client, key: str, expected_bot_id: int | None) -> None:
    multi_clients[client_id] = client
    work_loads[client_id] = 0
    client_keys[client_id] = key
    client_bot_ids[client_id] = expected_bot_id
    cleanup_registry.pop(client_id, None)
    Var.MULTI_CLIENT = len(multi_clients) > 1


async def _fail_secondary_start(
    client_id: int,
    client: Client,
    exc: Exception,
    report,
    *,
    prelogged: bool = False,
) -> _StartupOutcome:
    await _close_failed_client(client_id, client)
    auth_msg = classify_auth_error(exc, "MULTI_TOKEN") if report is not None else None
    should_log = not prelogged and auth_msg is None
    if should_log:
        logger.error(
            f"   ✖ Failed to start Client ID {client_id}. Error: {exc}", exc_info=exc)
    if _client_active(client):
        fatal = RuntimeError(f"Client {client_id} could not be started or stopped")
        fatal.__cause__ = exc
        return _StartupOutcome(client, exc, None, None, fatal)
    return _StartupOutcome(client, exc, None, None)


async def _start_one_client(
    client_id: int,
    key: str,
    token: str,
    report,
    semaphore: asyncio.Semaphore | None,
) -> _StartupOutcome:
    client: Client | None = None
    expected_bot_id = token_bot_id(token)
    if semaphore is not None:
        await semaphore.acquire()
    try:
        try:
            client = Client(
                api_hash=Var.API_HASH,
                api_id=Var.API_ID,
                bot_token=token,
                in_memory=True,
                name=str(client_id),
                no_updates=True,
                max_concurrent_transmissions=1000,
                sleep_threshold=Var.SLEEP_THRESHOLD
            )
            # Keep unverified starts out of routing and /doctor until checks pass.
            cleanup_registry[client_id] = client
            # Runs in the background, so a long login wait delays only this client.
            await with_flood_retry(lambda: client.start(), max_wait=None)
        finally:
            if semaphore is not None:
                semaphore.release()
    except asyncio.CancelledError as exc:
        if _cancellation_requested():
            _abandon_client(client_id, client)
            raise
        normalized = _unexpected_cancellation(client_id, "start", exc)
        if client is None:
            return _StartupOutcome(None, normalized, None, None)
        return await _fail_secondary_start(client_id, client, normalized, report, prelogged=True)
    except Exception as e:
        if client is None:
            auth_msg = classify_auth_error(e, "MULTI_TOKEN") if report is not None else None
            if auth_msg is None:
                logger.error(
                    f"   ✖ Failed to start Client ID {client_id}. Error: {e}", exc_info=e)
            return _StartupOutcome(None, e, None, None)
        return await _fail_secondary_start(client_id, client, e, report)
    except BaseException as exc:
        _abandon_client(client_id, client)
        return _StartupOutcome(client, None, None, None, exc)
    print(f"   ◎ Client ID {client_id} started")

    if report is None:
        _publish_client(client_id, client, key, expected_bot_id)
        return _StartupOutcome(client, None, None, None)

    try:
        check_results = await check_secondary_client(
            client, key, Var.BIN_CHANNEL, expected_bot_id, reuse_me=True)
    except asyncio.CancelledError as exc:
        if _cancellation_requested():
            _abandon_client(client_id, client)
            raise
        normalized = _unexpected_cancellation(client_id, "check", exc)
        return _StartupOutcome(client, None, None, normalized)
    except Exception as exc:
        return _StartupOutcome(client, None, None, exc)
    except BaseException as exc:
        _abandon_client(client_id, client)
        return _StartupOutcome(client, None, None, None, exc)

    if not any(status == FAIL for status, _text in check_results):
        _publish_client(client_id, client, key, expected_bot_id)
    return _StartupOutcome(client, None, check_results, None)


async def initialize_clients(report=None):
    print("╠══════════════════ INITIALIZING CLIENTS ═══════════════════╣")
    multi_clients[0] = StreamBot
    work_loads.setdefault(0, 0)
    Var.MULTI_CLIENT = False
    print("   ✓ Primary client initialized")

    parser = TokenParser()
    try:
        tokens = parser.parse_from_env()
    except Exception as e:
        logger.error(f"   ✖ Error parsing additional tokens: {e}", exc_info=True)
        print("   ▶ Primary client will be used.")
        return

    for warning in parser.warnings:
        if report is not None:
            report.add(WARN, f"⚠ {warning}")
        else:
            print(f"   ⚠ {warning}")

    if not tokens:
        print("   ◎ No additional clients found.")
        return

    def _record_start_error(key: str, error: Exception) -> None:
        if report is None:
            return
        msg = classify_auth_error(error, key)
        if msg is not None:
            report.add(FAIL, msg)
        else:
            reason = f"{type(error).__name__}: {error}".splitlines()[0]
            report.add(WARN, MSG_SECONDARY_CLIENT_START_FAILED.format(key=key, reason=reason))

    pending = [(client_id, key, token) for client_id, (key, token) in tokens.items() if token]
    client_keys.clear()
    client_bot_ids.clear()
    semaphore = (
        asyncio.Semaphore(Var.MAX_CONCURRENT_CLIENT_STARTUPS)
        if Var.MAX_CONCURRENT_CLIENT_STARTUPS > 0 else None
    )

    async def run_client(client_id: int, key: str, token: str) -> _StartupOutcome:
        try:
            return await _start_one_client(client_id, key, token, report, semaphore)
        except asyncio.CancelledError:
            raise
        except BaseException as exc:
            client = cleanup_registry.get(client_id)
            if client is not None:
                _abandon_client(client_id, client)
            return _StartupOutcome(client, None, None, None, exc)

    tasks = [
        asyncio.create_task(run_client(client_id, key, token), name=f"secondary_start_{client_id}")
        for client_id, key, token in pending
    ]
    try:
        raw_outcomes = await asyncio.gather(*tasks, return_exceptions=True)
    except asyncio.CancelledError:
        await cancel_and_join(tasks)
        raise

    outcomes: dict[int, _StartupOutcome] = {}
    worker_errors: dict[int, BaseException] = {}
    for (client_id, _key, _token), result in zip(pending, raw_outcomes, strict=True):
        if isinstance(result, _StartupOutcome):
            outcomes[client_id] = result
        elif isinstance(result, BaseException):
            worker_errors[client_id] = result

    cancelled_error: BaseException | None = None
    fatal_error: BaseException | None = None
    first_error: BaseException | None = None
    for client_id, (key, _token) in tokens.items():
        outcome = outcomes.get(client_id)
        if outcome is None:
            worker_error = worker_errors.get(client_id)
            if worker_error is not None:
                if isinstance(worker_error, asyncio.CancelledError):
                    if cancelled_error is None:
                        cancelled_error = worker_error
                elif fatal_error is None:
                    fatal_error = worker_error
            continue

        if outcome.start_error is not None:
            _record_start_error(key, outcome.start_error)
        if outcome.fatal_error is not None:
            _abandon_client(client_id, outcome.client)
            if fatal_error is None:
                fatal_error = outcome.fatal_error
            continue
        if outcome.start_error is not None or outcome.client is None:
            continue
        client = outcome.client

        if outcome.check_error is not None:
            _abandon_client(client_id, client)
            if first_error is None:
                first_error = outcome.check_error
            else:
                logger.error(
                    f"Additional secondary client check error: {outcome.check_error}",
                    exc_info=outcome.check_error)
            continue
        if outcome.check_results is None:
            continue

        if report is not None:
            report.extend(outcome.check_results)
        # Broken clients would 404 their share of requests.
        if any(status == FAIL for status, _text in outcome.check_results):
            _remove_routing(client_id)
            await _close_failed_client(client_id, client)
            if _client_active(client) and first_error is None:
                first_error = RuntimeError(f"Unusable client {client_id} remained connected")

    if cancelled_error is not None:
        if fatal_error is not None:
            logger.error(
                f"Secondary client fatal error during cancellation: {fatal_error}",
                exc_info=fatal_error)
        if first_error is not None:
            logger.error(
                f"Secondary client check error during cancellation: {first_error}",
                exc_info=first_error)
        raise cancelled_error
    if fatal_error is not None:
        if first_error is not None:
            logger.error(
                f"Secondary client check error alongside fatal error: {first_error}",
                exc_info=first_error)
        raise fatal_error
    if first_error is not None:
        raise first_error

    Var.MULTI_CLIENT = len(multi_clients) > 1
    if Var.MULTI_CLIENT:
        print("╠══════════════════════ MULTI-CLIENT ═══════════════════════╣")
        print(f"   ◎ Total Clients: {len(multi_clients)} (Including primary client)")

        print("   ▶ Initial workload distribution:")
        for client_id, load in work_loads.items():
            print(f"   • Client {client_id}: {load} tasks")

    else:
        print("╠═══════════════════════════════════════════════════════════╣")
        print("   ▶ No additional clients were initialized")
        print("   ▶ Primary client will handle all requests")

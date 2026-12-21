"""Live streaming capacity benchmark.

Requires config.env. Run from the repo root:

    python bench/capacity.py --message-id <id from BIN_CHANNEL>
"""

import argparse
import asyncio
import contextlib
import importlib
import io
import json
import logging
import math
import os
import re
import shutil
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import unquote_plus, urlsplit

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_SECRET_ENV_KEYS = {
    "API_HASH", "BOT_TOKEN", "DATABASE_URL", "CONFIG_ENV_B64", "URL_SHORTENER_API_KEY",
}

type Outcome = tuple[int, int, float | None, float, str | None, str | None]


def _secret_values() -> list[str]:
    secrets: set[str] = set()
    for key, value in os.environ.items():
        if key in _SECRET_ENV_KEYS or key.startswith("MULTI_TOKEN"):
            cleaned = value.strip()
            if len(cleaned) >= 4:
                secrets.add(cleaned)
            if key == "DATABASE_URL" and cleaned:
                try:
                    parsed = urlsplit(cleaned)
                    if parsed.username:
                        for part in (parsed.username, unquote_plus(parsed.username)):
                            if len(part) >= 4:
                                secrets.add(part)
                    if parsed.password:
                        for part in (parsed.password, unquote_plus(parsed.password)):
                            if len(part) >= 4:
                                secrets.add(part)
                    for item in re.split(r"[&;]", parsed.query):
                        if "=" not in item:
                            continue
                        raw_key, _, raw_val = item.partition("=")
                        if unquote_plus(raw_key).lower() in {
                            "session_token", "aws_session_token", "tlscertificatekeyfilepassword"
                        }:
                            for part in (raw_val, unquote_plus(raw_val)):
                                if len(part) >= 4:
                                    secrets.add(part)
                except ValueError:
                    pass
    return sorted(secrets, key=len, reverse=True)


def safe_text(text: str) -> str:
    for secret in _secret_values():
        text = text.replace(secret, "***")
    return text


@dataclass
class Metrics:
    rpc_active: int = 0
    rpc_peak: int = 0
    flood_errors: int = 0
    flood_wait_seconds: float = 0.0
    flood_log_waits: int = 0
    flood_log_seconds: float = 0.0
    ra_held: int = 0
    ra_held_peak: int = 0
    ra_waiters: int = 0
    ra_waiters_peak: int = 0
    setup_waiters: int = 0
    setup_waiters_peak: int = 0
    get_messages: int = 0
    rss_peak_mb: float = 0.0
    status_counts: Counter[int] = field(default_factory=Counter)

    def reset_run(self, baseline_mb: float) -> None:
        self.rpc_peak = self.rpc_active
        self.get_messages = 0
        self.flood_errors = 0
        self.flood_wait_seconds = 0.0
        self.flood_log_waits = 0
        self.flood_log_seconds = 0.0
        self.ra_held_peak = self.ra_held
        self.ra_waiters_peak = self.ra_waiters
        self.setup_waiters_peak = self.setup_waiters
        self.rss_peak_mb = baseline_mb
        self.status_counts = Counter()


METRICS = Metrics()


@dataclass
class _Instrumentation:
    handler: logging.Handler
    logger_names: tuple[str, ...]
    read_ahead_acquire: Any
    read_ahead_release: Any
    session_invoke: Any
    stream_file: Any
    runtime: SimpleNamespace


_ACTIVE: _Instrumentation | None = None


def _active_instrumentation() -> _Instrumentation:
    active = _ACTIVE
    if active is None:
        raise RuntimeError("benchmark instrumentation is not installed")
    return active


async def _tracked_read_ahead_acquire(self: Any) -> None:
    active = _active_instrumentation()
    waiting = self._budget.locked()
    if waiting:
        METRICS.ra_waiters += 1
        METRICS.ra_waiters_peak = max(METRICS.ra_waiters_peak, METRICS.ra_waiters)
    try:
        await active.read_ahead_acquire(self)
    finally:
        if waiting:
            METRICS.ra_waiters -= 1
    METRICS.ra_held += 1
    METRICS.ra_held_peak = max(METRICS.ra_held_peak, METRICS.ra_held)


def _tracked_read_ahead_release(self: Any) -> None:
    active = _active_instrumentation()
    before = self._held
    active.read_ahead_release(self)
    if before and self._held < before:
        METRICS.ra_held = max(0, METRICS.ra_held - 1)


async def _tracked_session_invoke(self: Any, query: Any, *args: Any, **kwargs: Any) -> Any:
    active = _active_instrumentation()
    rt = active.runtime
    if not isinstance(query, rt.raw.functions.upload.GetFile):
        # wzgram wraps calls such as GetMessages in InvokeWithoutUpdates.
        inner = getattr(query, "query", query)
        if isinstance(inner, (rt.raw.functions.channels.GetMessages,
                              rt.raw.functions.messages.GetMessages)):
            METRICS.get_messages += 1
        return await active.session_invoke(self, query, *args, **kwargs)
    METRICS.rpc_active += 1
    METRICS.rpc_peak = max(METRICS.rpc_peak, METRICS.rpc_active)
    try:
        return await active.session_invoke(self, query, *args, **kwargs)
    except (rt.FloodWait, rt.FloodPremiumWait) as exc:
        METRICS.flood_errors += 1
        try:
            METRICS.flood_wait_seconds += float(getattr(exc, "value", 0) or 0)
        except (TypeError, ValueError):
            pass
        raise
    finally:
        METRICS.rpc_active -= 1


class _TrackedStream:
    """Counts a stream in the setup queue until its first chunk or close."""

    __slots__ = ("_inner", "_setup_open")

    def __init__(self, inner: Any):
        self._inner = inner
        self._setup_open = True
        METRICS.setup_waiters += 1
        METRICS.setup_waiters_peak = max(METRICS.setup_waiters_peak, METRICS.setup_waiters)

    def _leave_setup(self) -> None:
        if self._setup_open:
            self._setup_open = False
            METRICS.setup_waiters -= 1

    def __aiter__(self) -> _TrackedStream:
        return self

    async def __anext__(self) -> Any:
        try:
            chunk = await self._inner.__anext__()
        except BaseException:
            self._leave_setup()
            raise
        self._leave_setup()
        return chunk

    async def aclose(self) -> None:
        self._leave_setup()
        aclose = getattr(self._inner, "aclose", None)
        if aclose is not None:
            await aclose()


def _tracked_stream_file(
    self: Any,
    media_ref: Any,
    offset: int = 0,
    limit: int = 0,
    budget: Any = None,
    max_flood_wait: Any = None,
    deadline: Any = None,
    expected_unique_id: str | None = None,
) -> _TrackedStream:
    active = _active_instrumentation()
    return _TrackedStream(active.stream_file(
        self, media_ref, offset=offset, limit=limit, budget=budget,
        max_flood_wait=max_flood_wait, deadline=deadline, expected_unique_id=expected_unique_id,
    ))


class _FloodLogHandler(logging.Handler):
    _wait = re.compile(r"waiting for\s+([0-9]+(?:\.[0-9]+)?(?:e[+-]?[0-9]+)?)\s+seconds", re.IGNORECASE)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = record.getMessage()
        except (IndexError, KeyError, TypeError, ValueError):
            return
        lowered = message.lower()
        if "upload.getfile" not in lowered or "waiting for" not in lowered:
            return
        METRICS.flood_log_waits += 1
        match = self._wait.search(message)
        if match:
            try:
                METRICS.flood_log_seconds += float(match.group(1))
            except ValueError:
                pass


def install_instrumentation(rt: SimpleNamespace) -> _Instrumentation:
    global _ACTIVE
    handler = _FloodLogHandler()
    logger_names = tuple(dict.fromkeys((
        rt.pg_client.Client.get_file.__module__,
        rt.Session.__module__,
    )))
    active = _Instrumentation(
        handler=handler,
        logger_names=logger_names,
        read_ahead_acquire=rt.ReadAhead.acquire,
        read_ahead_release=rt.ReadAhead.release,
        session_invoke=rt.Session.invoke,
        stream_file=rt.ByteStreamer.stream_file,
        runtime=rt,
    )
    _ACTIVE = active
    rt.ReadAhead.acquire = _tracked_read_ahead_acquire
    rt.ReadAhead.release = _tracked_read_ahead_release
    rt.Session.invoke = _tracked_session_invoke
    rt.ByteStreamer.stream_file = _tracked_stream_file
    for name in logger_names:
        logging.getLogger(name).addHandler(handler)
    return active


def remove_instrumentation(rt: SimpleNamespace, active: _Instrumentation) -> None:
    global _ACTIVE
    rt.ReadAhead.acquire = active.read_ahead_acquire
    rt.ReadAhead.release = active.read_ahead_release
    rt.Session.invoke = active.session_invoke
    rt.ByteStreamer.stream_file = active.stream_file
    for name in active.logger_names:
        logging.getLogger(name).removeHandler(active.handler)
    if _ACTIVE is active:
        _ACTIVE = None


def _load_runtime() -> SimpleNamespace:
    # Importing Thunder loads config and applies auto tuning before wzgram imports.
    importlib.import_module("Thunder")

    import aiohttp
    import psutil
    import pyrogram
    from aiohttp import web
    from pyrogram import client as pg_client, raw
    from pyrogram.errors import FloodPremiumWait, FloodWait
    from pyrogram.session.session import Session

    from Thunder.bot import StreamBot, multi_clients, work_loads
    from Thunder.bot.clients import cleanup_clients, close_client_storage, initialize_clients
    from Thunder.server import stream_routes as sr
    from Thunder.utils import logger as thunder_logger, preflight
    from Thunder.utils.bot_utils import build_fallback_token, build_media_paths
    from Thunder.utils.canonical_files import drain_background_touch_tasks
    from Thunder.utils.custom_dl import CHUNK_SIZE, ByteStreamer
    from Thunder.utils.database import db
    from Thunder.utils.flood_wait import with_flood_retry
    from Thunder.utils.shortener import close_shortener

    console_handler = getattr(thunder_logger, "console_handler", None)
    if console_handler is not None and hasattr(console_handler, "setStream"):
        console_handler.setStream(sys.stderr)
    from Thunder.vars import Var

    return SimpleNamespace(
        aiohttp=aiohttp,
        psutil=psutil,
        pyrogram=pyrogram,
        pg_client=pg_client,
        web=web,
        raw=raw,
        FloodWait=FloodWait,
        FloodPremiumWait=FloodPremiumWait,
        Session=Session,
        ReadAhead=pg_client.ReadAhead,
        StreamBot=StreamBot,
        multi_clients=multi_clients,
        work_loads=work_loads,
        cleanup_clients=cleanup_clients,
        close_client_storage=close_client_storage,
        initialize_clients=initialize_clients,
        sr=sr,
        build_fallback_token=build_fallback_token,
        build_media_paths=build_media_paths,
        preflight=preflight,
        drain_background_touch_tasks=drain_background_touch_tasks,
        CHUNK_SIZE=CHUNK_SIZE,
        ByteStreamer=ByteStreamer,
        db=db,
        with_flood_retry=with_flood_retry,
        close_shortener=close_shortener,
        Var=Var,
    )


def persist_secondary_sessions(clients: Any, session_dir: str) -> None:
    """Keep secondary bots, normally in-memory, on disk so later runs skip their logins."""
    create = clients.Client

    def create_persistent(**kwargs: Any) -> Any:
        kwargs.update(in_memory=False, workdir=session_dir, name=f"client-{kwargs['name']}")
        return create(**kwargs)

    clients.Client = create_persistent


def _new_loop() -> asyncio.AbstractEventLoop:
    for name in ("uvloop", "winloop"):
        try:
            backend = importlib.import_module(name)
            return backend.new_event_loop()
        except (ImportError, OSError, RuntimeError):
            continue
    return asyncio.new_event_loop()


def _shutdown_loop(loop: asyncio.AbstractEventLoop) -> None:
    try:
        pending = [task for task in asyncio.all_tasks(loop) if not task.done()]
        for task in pending:
            task.cancel()
        if pending:
            loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
        loop.run_until_complete(loop.shutdown_asyncgens())
        shutdown_executor = getattr(loop, "shutdown_default_executor", None)
        if shutdown_executor is not None:
            loop.run_until_complete(shutdown_executor())
    finally:
        loop.close()


def _stop_logger(logger_mod: Any) -> None:
    if logger_mod is None:
        return
    listener = getattr(logger_mod, "listener", None)
    if listener is not None:
        with contextlib.suppress(Exception):
            listener.stop()
    file_handler = getattr(logger_mod, "file_handler", None)
    if file_handler is not None:
        with contextlib.suppress(Exception):
            file_handler.close()


async def sample_memory(rt: SimpleNamespace, stop: asyncio.Event) -> None:
    process = rt.psutil.Process()
    while not stop.is_set():
        rss = process.memory_info().rss / (1024 * 1024)
        METRICS.rss_peak_mb = max(METRICS.rss_peak_mb, rss)
        try:
            await asyncio.wait_for(stop.wait(), timeout=0.05)
        except TimeoutError:
            pass


async def wait_for_slots_released(rt: SimpleNamespace, wait_limit: float = 5.0) -> dict[str, int]:
    deadline = time.monotonic() + wait_limit
    while time.monotonic() < deadline:
        if (sum(rt.work_loads.values()) == 0 and METRICS.ra_held == 0
                and METRICS.rpc_active == 0 and METRICS.setup_waiters == 0):
            break
        await asyncio.sleep(0.02)
    return {
        "work": sum(rt.work_loads.values()),
        "ra": METRICS.ra_held,
        "rpc": METRICS.rpc_active,
        "setup": METRICS.setup_waiters,
    }


def percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(len(ordered) * pct / 100))
    return ordered[min(rank, len(ordered)) - 1]


def clamp_chunks(chunks: int, file_size: int, chunk_size: int) -> int:
    total_chunks = max(1, (file_size + chunk_size - 1) // chunk_size)
    return max(1, min(chunks, total_chunks))


def warmup_stream_count(client_count: int, cap: int) -> int:
    streams = max(1, client_count)
    if cap > 0:
        return min(streams, cap)
    return streams


def _aggregate_outcomes(outcomes: Sequence[Outcome]) -> dict[str, Any]:
    statuses: Counter[int] = Counter()
    errors: Counter[str] = Counter()
    retry_after: dict[int, set[str]] = {}
    ttfb: list[float] = []
    total: list[float] = []
    bytes_received = 0
    ok = 0
    for status, received, first_byte, elapsed, error, retry_after_value in outcomes:
        statuses[status] += 1
        bytes_received += received
        if error:
            errors[error] += 1
        if retry_after_value:
            retry_after.setdefault(status, set()).add(retry_after_value)
        if status in (200, 206) and not error:
            ok += 1
            ttfb.append(first_byte if first_byte is not None else elapsed)
            total.append(elapsed)
    return {
        "statuses": statuses,
        "errors": errors,
        "retry_after": {
            str(status): sorted(values) for status, values in sorted(retry_after.items())
        },
        "ok": ok,
        "bytes": bytes_received,
        "ttfb": ttfb,
        "total": total,
    }


async def fetch_target(rt: SimpleNamespace, message_id: int) -> dict[str, Any]:
    streamer = rt.sr.get_streamer(0)
    message = await streamer.get_message(message_id)
    info = streamer.get_file_info_sync(message)
    unique_id = info.get("unique_id")
    if not unique_id:
        raise RuntimeError(f"Message {message_id} has no unique ID")
    return {
        "token": rt.build_fallback_token(message_id, str(unique_id)),
        "file_size": int(info.get("file_size") or 0),
    }


async def request_stream(
    session: Any,
    url: str,
    byte_range: str,
    start_barrier: asyncio.Event,
    expected_bytes: int | None = None,
) -> Outcome:
    await start_barrier.wait()
    started = time.monotonic()
    status = 0
    received = 0
    first_byte_at: float | None = None
    try:
        async with session.get(url, headers={"Range": byte_range}) as response:
            status = response.status
            retry_after = response.headers.get("Retry-After")
            if status not in (200, 206):
                await response.read()
                return status, 0, None, time.monotonic() - started, None, retry_after
            async for chunk in response.content.iter_chunked(65536):
                if chunk:
                    if first_byte_at is None:
                        first_byte_at = time.monotonic() - started
                    received += len(chunk)
            total = time.monotonic() - started
            error = None
            if expected_bytes is not None:
                if received < expected_bytes:
                    error = f"ShortRead:{received}/{expected_bytes}"
                elif received > expected_bytes:
                    error = f"LengthMismatch:{received}/{expected_bytes}"
            return status, received, first_byte_at, total, error, retry_after
    except Exception as exc:
        return status, received, first_byte_at, time.monotonic() - started, type(exc).__name__, None


async def run_scenario(
    rt: SimpleNamespace,
    base_url: str,
    message_id: int,
    target: dict[str, Any],
    active_ids: list[int],
    streams: int,
    chunks: int,
) -> dict[str, Any]:
    rt.work_loads.clear()
    for client_id in active_ids:
        rt.work_loads[client_id] = 0
    rt.sr.reset_selection_state()

    chunk_size = rt.CHUNK_SIZE
    file_size = target["file_size"]
    clamped_chunks = clamp_chunks(chunks, file_size, chunk_size)
    total_chunks = max(1, (file_size + chunk_size - 1) // chunk_size)
    max_start = max(0, total_chunks - clamped_chunks)
    download_path, _, _ = rt.build_media_paths(target["token"], "bench")
    url = f"{base_url}{download_path}"

    process = rt.psutil.Process()
    baseline_mb = process.memory_info().rss / (1024 * 1024)
    METRICS.reset_run(baseline_mb)
    stop_sampler = asyncio.Event()
    sampler = asyncio.create_task(
        sample_memory(rt, stop_sampler), name="bench_memory_sampler")
    barrier = asyncio.Event()
    connector = rt.aiohttp.TCPConnector(limit=0)
    timeout = rt.aiohttp.ClientTimeout(total=60, sock_read=30)
    tasks: list[asyncio.Task[Outcome]] = []
    try:
        async with rt.aiohttp.ClientSession(connector=connector, timeout=timeout) as session:
            for index in range(streams):
                start_chunk = (index * clamped_chunks) % (max_start + 1) if max_start else 0
                start = start_chunk * chunk_size
                end = min(file_size - 1, start + clamped_chunks * chunk_size - 1)
                expected_bytes = end - start + 1
                byte_range = f"bytes={start}-{end}"
                tasks.append(asyncio.create_task(
                    request_stream(session, url, byte_range, barrier, expected_bytes=expected_bytes),
                    name=f"bench_stream_{index}",
                ))
            barrier.set()
            outcomes = await asyncio.gather(*tasks)
    finally:
        barrier.set()
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        stop_sampler.set()
        await asyncio.gather(sampler, return_exceptions=True)

    summary = _aggregate_outcomes(outcomes)
    statuses: Counter[int] = summary["statuses"]
    METRICS.status_counts.update(statuses)
    leftovers = await wait_for_slots_released(rt)
    if any(leftovers.values()):
        print(f"warning: slots not released after scenario: {leftovers}", file=sys.stderr)

    result: dict[str, Any] = {
        "clients": len(active_ids),
        "streams": streams,
        "chunks_per_stream": clamped_chunks,
        "statuses": dict(sorted(statuses.items())),
        "retry_after": summary["retry_after"],
        "errors": dict(summary["errors"]),
        "ok": summary["ok"],
        "bytes": summary["bytes"],
        "rss_baseline_mb": round(baseline_mb, 1),
        "rss_peak_mb": round(METRICS.rss_peak_mb, 1),
        "rss_delta_mb": round(max(0.0, METRICS.rss_peak_mb - baseline_mb), 1),
        "getfile_rpc_peak": METRICS.rpc_peak,
        "read_ahead_held_peak": METRICS.ra_held_peak,
        "read_ahead_waiters_peak": METRICS.ra_waiters_peak,
        "setup_queue_peak": METRICS.setup_waiters_peak,
        "ttfb_p50_s": percentile(summary["ttfb"], 50),
        "ttfb_p95_s": percentile(summary["ttfb"], 95),
        "ttfb_p99_s": percentile(summary["ttfb"], 99),
        "total_p50_s": percentile(summary["total"], 50),
        "total_p95_s": percentile(summary["total"], 95),
        "total_p99_s": percentile(summary["total"], 99),
        "flood_errors": METRICS.flood_errors,
        "flood_wait_seconds": round(METRICS.flood_wait_seconds, 1),
        "flood_log_waits": METRICS.flood_log_waits,
        "flood_log_seconds": round(METRICS.flood_log_seconds, 1),
        "slots_left": leftovers,
    }
    return result


# movi-player 0.4.1 HttpSource: 4 MiB first range, 8 MiB after, next range requested at
# the current one's halfway point (at most two in flight); a seek restarts at 8 MiB.
PLAYER_FIRST_RANGE = 4 * 1024 * 1024
PLAYER_RANGE = 8 * 1024 * 1024


def plan_player_ranges(file_size: int, start: int, budget: int, first: int) -> list[tuple[int, int]]:
    """Inclusive (start, end) ranges covering `budget` bytes from `start`."""
    ranges: list[tuple[int, int]] = []
    position = start
    stop = min(file_size, start + budget)
    size = first
    while position < stop:
        end = min(stop, position + size) - 1
        ranges.append((position, end))
        position = end + 1
        size = PLAYER_RANGE
    return ranges


def seek_offsets(file_size: int, seeks: int, align: int) -> list[int]:
    """Evenly spaced, chunk-aligned seek targets after the opening position."""
    offsets = []
    for index in range(1, seeks + 1):
        offset = (file_size * index // (seeks + 1)) // align * align
        if 0 < offset < file_size and offset not in offsets:
            offsets.append(offset)
    return offsets


async def request_range(
    session: Any, url: str, start: int, end: int, half: asyncio.Event,
) -> Outcome:
    """GET one bounded range; `half` is set once half the bytes arrive or the request ends."""
    started = time.monotonic()
    status = 0
    received = 0
    first_byte_at: float | None = None
    expected = end - start + 1
    try:
        async with session.get(url, headers={"Range": f"bytes={start}-{end}"}) as response:
            status = response.status
            retry_after = response.headers.get("Retry-After")
            if status not in (200, 206):
                await response.read()
                return status, 0, None, time.monotonic() - started, None, retry_after
            async for chunk in response.content.iter_chunked(65536):
                if chunk:
                    if first_byte_at is None:
                        first_byte_at = time.monotonic() - started
                    received += len(chunk)
                    if received * 2 >= expected:
                        half.set()
            error = None if received == expected else f"ShortRead:{received}/{expected}"
            return status, received, first_byte_at, time.monotonic() - started, error, retry_after
    except Exception as exc:
        return status, received, first_byte_at, time.monotonic() - started, type(exc).__name__, None
    finally:
        half.set()


async def player_viewer(
    session: Any,
    url: str,
    file_size: int,
    budget: int,
    seeks: list[int],
    barrier: asyncio.Event,
) -> list[tuple[str, Outcome]]:
    """One viewer: HEAD, an opening read, then each seek, two ranges in flight at most."""
    await barrier.wait()
    results: list[tuple[str, Outcome]] = []
    started = time.monotonic()
    try:
        async with session.head(url) as response:
            results.append(("head", (response.status, 0, None, time.monotonic() - started, None,
                                     response.headers.get("Retry-After"))))
    except Exception as exc:
        results.append(("head", (0, 0, None, time.monotonic() - started, type(exc).__name__, None)))
        return results

    positions = [("start", 0, PLAYER_FIRST_RANGE)] + [("seek", offset, PLAYER_RANGE) for offset in seeks]
    for kind, position, first in positions:
        ranges = plan_player_ranges(file_size, position, budget, first)
        current: asyncio.Task[Outcome] | None = None
        current_half = asyncio.Event()
        for index, (start, end) in enumerate(ranges):
            half = asyncio.Event()
            if current is not None:
                await current_half.wait()
            task = asyncio.create_task(request_range(session, url, start, end, half))
            if current is not None:
                results.append(("cont" if index > 1 else kind, await current))
            current, current_half = task, half
        if current is not None:
            results.append(("cont" if len(ranges) > 1 else kind, await current))
    return results


async def reset_client_state(rt: SimpleNamespace) -> None:
    """Drop message caches and idle media sessions so each player run starts cold."""
    rt.sr.streamers.clear()
    for client in list(rt.multi_clients.values()):
        reap = getattr(client, "reap_media_sessions", None)
        if reap is None:
            continue
        try:
            await reap(idle_timeout=0)
        except Exception as exc:
            print(f"media session reset failed: {type(exc).__name__}: {safe_text(str(exc))}",
                  file=sys.stderr)


async def run_player_scenario(
    rt: SimpleNamespace,
    base_url: str,
    target: dict[str, Any],
    active_ids: list[int],
    viewers: int,
    budget: int,
    seeks: int,
    affinity: bool,
) -> dict[str, Any]:
    rt.work_loads.clear()
    for client_id in active_ids:
        rt.work_loads[client_id] = 0
    rt.sr.reset_selection_state()
    await reset_client_state(rt)

    file_size = target["file_size"]
    download_path, _, _ = rt.build_media_paths(target["token"], "bench")
    url = f"{base_url}{download_path}"
    offsets = seek_offsets(file_size, seeks, rt.CHUNK_SIZE)

    original_select = rt.sr.select_optimal_client
    original_entries = rt.sr.MAX_AFFINITY_ENTRIES
    picks: Counter[int] = Counter()

    def tracked_select(affinity_key: int | None = None) -> Any:
        selected = original_select(affinity_key)
        picks[selected[0]] += 1
        return selected

    rt.sr.select_optimal_client = tracked_select
    if not affinity:
        rt.sr.MAX_AFFINITY_ENTRIES = 0

    METRICS.reset_run(0.0)
    barrier = asyncio.Event()
    connector = rt.aiohttp.TCPConnector(limit=0)
    timeout = rt.aiohttp.ClientTimeout(total=120, sock_read=30)
    tasks: list[asyncio.Task[list[tuple[str, Outcome]]]] = []
    wall_started = time.monotonic()
    try:
        async with rt.aiohttp.ClientSession(connector=connector, timeout=timeout) as session:
            for index in range(viewers):
                tasks.append(asyncio.create_task(
                    player_viewer(session, url, file_size, budget, offsets, barrier),
                    name=f"bench_viewer_{index}",
                ))
            barrier.set()
            viewer_results = await asyncio.gather(*tasks)
    finally:
        barrier.set()
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        rt.sr.select_optimal_client = original_select
        rt.sr.MAX_AFFINITY_ENTRIES = original_entries
    wall = time.monotonic() - wall_started

    by_kind: dict[str, list[Outcome]] = {}
    for results in viewer_results:
        for kind, outcome in results:
            by_kind.setdefault(kind, []).append(outcome)
    every = [outcome for outcomes in by_kind.values() for outcome in outcomes]
    summary = _aggregate_outcomes(every)
    leftovers = await wait_for_slots_released(rt)
    if any(leftovers.values()):
        print(f"warning: slots not released after scenario: {leftovers}", file=sys.stderr)

    def ttfb(kind: str, pct: float) -> float | None:
        return percentile(_aggregate_outcomes(by_kind.get(kind, []))["ttfb"], pct)

    return {
        "clients": len(active_ids),
        "viewers": viewers,
        "affinity": affinity,
        "requests": len(every),
        "ok": summary["ok"],
        "statuses": dict(sorted(summary["statuses"].items())),
        "errors": dict(summary["errors"]),
        "bytes": summary["bytes"],
        "mib_per_s": round(summary["bytes"] / (1024 * 1024) / wall, 1) if wall > 0 else None,
        "start_ttfb_p50_s": ttfb("start", 50),
        "start_ttfb_p95_s": ttfb("start", 95),
        "seek_ttfb_p50_s": ttfb("seek", 50),
        "seek_ttfb_p95_s": ttfb("seek", 95),
        "cont_ttfb_p50_s": ttfb("cont", 50),
        "cont_ttfb_p95_s": ttfb("cont", 95),
        "get_messages": METRICS.get_messages,
        "clients_used": len(picks),
        "flood_errors": METRICS.flood_errors,
        "flood_log_waits": METRICS.flood_log_waits,
        "slots_left": leftovers,
    }


def print_player_markdown(results: list[dict[str, Any]], meta: dict[str, Any]) -> None:
    print(f"# player benchmark — {meta['started_at']}")
    print(f"python {meta['python']}, wzgram {meta['wzgram']}, aiohttp {meta['aiohttp']}, "
          f"message {meta['message_id']} ({meta['file_size']} bytes), "
          f"{meta['player_mib']} MiB per position, {meta['seeks']} seek(s), "
          f"clients available {meta['clients_available']}; each run starts cold")
    print()
    print("| clients | viewers | affinity | requests | 2xx | statuses | errors | MiB/s | "
          "start TTFB p50 s | start TTFB p95 s | seek TTFB p50 s | seek TTFB p95 s | "
          "cont TTFB p50 s | cont TTFB p95 s | GetMessages | clients used | flood errors | "
          "flood log waits | slots left |")
    print("| ---: | ---: | :--- | ---: | ---: | :--- | :--- | ---: | ---: | ---: | ---: | ---: | "
          "---: | ---: | ---: | ---: | ---: | ---: | :--- |")
    for row in results:
        errors_str = ", ".join(f"{k}:{v}" for k, v in sorted(row.get("errors", {}).items())) or "-"
        left_str = ", ".join(f"{k}:{v}" for k, v in row.get("slots_left", {}).items() if v) or "0"
        rate = "-" if row["mib_per_s"] is None else f"{row['mib_per_s']:.1f}"
        print(
            f"| {row['clients']} | {row['viewers']} | {'on' if row['affinity'] else 'off'} | "
            f"{row['requests']} | {row['ok']} | {format_statuses(row['statuses'])} | {errors_str} | "
            f"{rate} | {format_seconds(row['start_ttfb_p50_s'])} | "
            f"{format_seconds(row['start_ttfb_p95_s'])} | {format_seconds(row['seek_ttfb_p50_s'])} | "
            f"{format_seconds(row['seek_ttfb_p95_s'])} | {format_seconds(row['cont_ttfb_p50_s'])} | "
            f"{format_seconds(row['cont_ttfb_p95_s'])} | {row['get_messages']} | "
            f"{row['clients_used']} | {row['flood_errors']} | {row['flood_log_waits']} | {left_str} |"
        )


def format_seconds(value: float | None) -> str:
    return "-" if value is None else f"{value:.2f}"


def format_statuses(statuses: dict[int, int]) -> str:
    return ", ".join(f"{status}:{count}" for status, count in sorted(statuses.items())) or "-"


def format_retry_after(retry_after: dict[str, list[str]]) -> str:
    return ", ".join(
        f"{status}:{'/'.join(values)}" for status, values in retry_after.items()
    ) or "-"


def print_markdown(results: list[dict[str, Any]], meta: dict[str, Any]) -> None:
    print(f"# capacity benchmark — {meta['started_at']}")
    print(f"python {meta['python']}, wzgram {meta['wzgram']}, aiohttp {meta['aiohttp']}, "
          f"message {meta['message_id']} ({meta['file_size']} bytes), "
          f"{meta['chunks_per_stream']} chunk(s)/stream, clients available {meta['clients_available']}")
    print()
    print("| clients | streams | 2xx | statuses | errors | Retry-After | RSS peak MB | RSS +MB | "
          "GetFile RPC peak | RA held peak | RA waiters peak | setup queue peak | TTFB p50 s | "
          "TTFB p95 s | TTFB p99 s | total p95 s | total p99 s | flood errors | flood s | "
          "flood log waits | flood log s | slots left |")
    print("| ---: | ---: | ---: | :--- | :--- | :--- | ---: | ---: | ---: | ---: | ---: | "
          "---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- |")
    for row in results:
        errors_str = ", ".join(f"{k}:{v}" for k, v in sorted(row.get("errors", {}).items())) or "-"
        leftovers = row.get("slots_left", {})
        left_str = ", ".join(f"{k}:{v}" for k, v in leftovers.items() if v) or "0"
        print(
            f"| {row['clients']} | {row['streams']} | {row['ok']} | "
            f"{format_statuses(row['statuses'])} | {errors_str} | "
            f"{format_retry_after(row.get('retry_after', {}))} | {row['rss_peak_mb']:.1f} | "
            f"{row['rss_delta_mb']:.1f} | {row['getfile_rpc_peak']} | "
            f"{row['read_ahead_held_peak']} | {row['read_ahead_waiters_peak']} | "
            f"{row['setup_queue_peak']} | {format_seconds(row['ttfb_p50_s'])} | "
            f"{format_seconds(row['ttfb_p95_s'])} | {format_seconds(row['ttfb_p99_s'])} | "
            f"{format_seconds(row['total_p95_s'])} | {format_seconds(row['total_p99_s'])} | "
            f"{row['flood_errors']} | {row.get('flood_wait_seconds', 0.0):.1f} | "
            f"{row['flood_log_waits']} | {row.get('flood_log_seconds', 0.0):.1f} | {left_str} |"
        )


def parse_pairs(pairs_text: str) -> list[tuple[int, int]]:
    pairs = []
    for item in pairs_text.split(","):
        item = item.strip()
        if not item:
            continue
        left, _, right = item.partition(":")
        pairs.append((int(left), int(right)))
    return pairs


async def _cleanup_benchmark(
    rt: SimpleNamespace,
    runner: Any,
    active: _Instrumentation,
) -> None:
    async def step(label: str, action: Callable[[], Awaitable[Any]]) -> None:
        try:
            await asyncio.wait_for(action(), timeout=15.0)
        except Exception as exc:
            print(
                f"cleanup {label} failed: {type(exc).__name__}: {safe_text(str(exc))}",
                file=sys.stderr,
            )

    secondary_clients = [
        client
        for client in {
            id(client): client
            for source in (
                getattr(rt, "multi_clients", {}),
                getattr(rt, "cleanup_registry", {}),
            )
            for client in list(source.values())
        }.values()
        if client is not rt.StreamBot
    ]
    if runner is not None:
        await step("runner", runner.cleanup)
    await step("clients", rt.cleanup_clients)
    for client in secondary_clients:
        if getattr(getattr(client, "storage", None), "conn", None) is not None:
            await step(
                "secondary storage",
                lambda target=client: rt.close_client_storage(target),
            )
    if getattr(rt.StreamBot, "is_initialized", False) or getattr(rt.StreamBot, "is_connected", False):
        await step("bot stop", lambda: rt.with_flood_retry(lambda: rt.StreamBot.stop()))
    await step("client storage", lambda: rt.close_client_storage(rt.StreamBot))
    await step("background touches", rt.drain_background_touch_tasks)
    await step("database", rt.db.close)
    await step("shortener", rt.close_shortener)
    remove_instrumentation(rt, active)


async def amain(rt: SimpleNamespace, args: argparse.Namespace) -> int:
    active = install_instrumentation(rt)
    started_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    metadata: dict[str, Any] = {
        "started_at": started_at,
        "python": sys.version.split()[0],
        "wzgram": getattr(rt.pyrogram, "__version__", "unknown"),
        "aiohttp": rt.aiohttp.__version__,
        "message_id": args.message_id,
        "chunks_per_stream": args.chunks,
    }
    results: list[dict[str, Any]] = []
    runner = None
    try:
        startup_stdout = io.StringIO()
        with contextlib.redirect_stdout(startup_stdout):
            await rt.with_flood_retry(lambda: rt.StreamBot.start())
            report = rt.preflight.Report()
            await rt.initialize_clients(report)
        print(f"started clients: {len(rt.multi_clients)} "
              f"(failures={len(report.failures)}, warnings={len(report.warnings)})",
              file=sys.stderr)
        if report.failures:
            for _status, text in report.failures:
                print(f"startup failure: {safe_text(text.splitlines()[0])}", file=sys.stderr)
        available_ids = sorted(rt.multi_clients)
        metadata["clients_available"] = len(available_ids)
        if not available_ids or 0 not in rt.multi_clients:
            print("no usable clients", file=sys.stderr)
            return 1

        target = await fetch_target(rt, args.message_id)
        metadata["file_size"] = target["file_size"]
        if not target["token"] or target["file_size"] <= 0:
            print("message has no streamable media", file=sys.stderr)
            return 1
        metadata["chunks_per_stream"] = clamp_chunks(
            args.chunks, target["file_size"], rt.CHUNK_SIZE)

        app = rt.web.Application()
        app.add_routes(rt.sr.routes)
        runner = rt.web.AppRunner(app, handler_cancellation=True, shutdown_timeout=5)
        await runner.setup()
        site = rt.web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        base_url = f"http://127.0.0.1:{site.port}"

        pairs = args.pair_list

        if args.warmup:
            warm_ids = available_ids[:max(1, min(len(available_ids), args.warmup_clients))]
            warm_streams = warmup_stream_count(
                len(warm_ids), rt.Var.MAX_CONCURRENT_STREAMS_TOTAL)
            await run_scenario(rt, base_url, args.message_id, target, warm_ids,
                               warm_streams, args.chunks)
            print(f"warmup: {len(warm_ids)} client(s), statuses {format_statuses(dict(METRICS.status_counts))}",
                  file=sys.stderr)

        exit_code = 0
        variants: tuple[bool, ...] = ()
        if args.player:
            variants = {"on": (True,), "off": (False,), "both": (False, True)}[args.affinity]
            metadata["player_mib"] = args.player_mib
            metadata["seeks"] = args.seeks
        for client_count, streams in pairs:
            if client_count > len(available_ids):
                print(f"skip {client_count} clients: only {len(available_ids)} available",
                      file=sys.stderr)
                continue
            active_ids = available_ids[:client_count]
            rows: list[dict[str, Any]] = []
            if args.player:
                for affinity in variants:
                    rows.append(await run_player_scenario(
                        rt, base_url, target, active_ids, streams,
                        args.player_mib * 1024 * 1024, args.seeks, affinity))
            else:
                rows.append(await run_scenario(rt, base_url, args.message_id, target, active_ids,
                                               streams, args.chunks))
            for row in rows:
                results.append(row)
                ttfb_key = "seek_ttfb_p95_s" if args.player else "ttfb_p95_s"
                print(f"done clients={client_count} streams={streams} "
                      f"statuses={format_statuses(row['statuses'])} "
                      f"ttfb_p95={format_seconds(row[ttfb_key])}s",
                      file=sys.stderr, flush=True)
            if any(any(row["slots_left"].values()) for row in rows):
                print(f"aborting: unreleased slots {rows[-1]['slots_left']}", file=sys.stderr)
                exit_code = 1
                break

        metadata["results"] = results
        if args.json:
            print(json.dumps(metadata, indent=2, sort_keys=True))
        else:
            print()
            (print_player_markdown if args.player else print_markdown)(results, metadata)
        return exit_code
    except Exception as exc:
        print(f"benchmark failed: {type(exc).__name__}: {safe_text(str(exc))}", file=sys.stderr)
        return 1
    finally:
        await _cleanup_benchmark(rt, runner, active)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--message-id", type=int, default=None,
                        help="streamable media message ID in BIN_CHANNEL")
    parser.add_argument("--clients", default="1,4,8", help="comma-separated client counts")
    parser.add_argument("--streams", default="1,8,16,32",
                        help="comma-separated concurrent stream counts")
    parser.add_argument("--pairs", default="",
                        help="comma-separated clients:streams pairs instead of a cross product")
    parser.add_argument("--chunks", type=int, default=4,
                        help="1 MiB chunks to request per stream")
    parser.add_argument("--warmup", action="store_true", default=False,
                        help="run one throwaway round before measuring")
    parser.add_argument("--warmup-clients", type=int, default=8)
    parser.add_argument("--session-dir", default=None,
                        help="keep bot sessions here so later runs do not log in again")
    parser.add_argument("--json", action="store_true", help="emit JSON instead of Markdown")
    parser.add_argument("--player", action="store_true",
                        help="replay movi-player's range pattern; streams count viewers")
    parser.add_argument("--player-mib", type=int, default=32,
                        help="MiB each viewer reads at the start and after each seek")
    parser.add_argument("--seeks", type=int, default=3, help="seeks per viewer")
    parser.add_argument("--affinity", choices=("on", "off", "both"), default=None,
                        help="client affinity in --player runs (default: both)")
    args = parser.parse_args(argv)
    if args.chunks < 1:
        parser.error("--chunks must be >= 1")
    if args.player_mib < 1:
        parser.error("--player-mib must be >= 1")
    if args.seeks < 0:
        parser.error("--seeks must be >= 0")
    if args.affinity is not None and not args.player:
        parser.error("--affinity requires --player")
    if args.player and args.affinity is None:
        args.affinity = "both"
    if args.warmup_clients < 1:
        parser.error("--warmup-clients must be >= 1")
    if args.pairs:
        try:
            pairs = parse_pairs(args.pairs)
        except ValueError:
            parser.error("--pairs must be comma-separated positive clients:streams pairs")
        if not pairs or any(c < 1 or s < 1 for c, s in pairs):
            parser.error("--pairs must be comma-separated positive clients:streams pairs")
        args.pair_list = pairs
    else:
        try:
            client_counts = [int(v) for v in args.clients.split(",") if v.strip()]
            stream_counts = [int(v) for v in args.streams.split(",") if v.strip()]
        except ValueError:
            parser.error("--clients and --streams must be comma-separated positive integers")
        if not client_counts or any(c < 1 for c in client_counts):
            parser.error("--clients must be comma-separated positive integers")
        if not stream_counts or any(s < 1 for s in stream_counts):
            parser.error("--streams must be comma-separated positive integers")
        args.pair_list = [(c, s) for c in client_counts for s in stream_counts]
    if args.message_id is None:
        raw_message_id = os.getenv("BENCH_MESSAGE_ID", "0").strip() or "0"
        try:
            args.message_id = int(raw_message_id)
        except ValueError:
            parser.error(f"BENCH_MESSAGE_ID must be an integer, not {raw_message_id!r}")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.message_id <= 0:
        print("pass --message-id or set BENCH_MESSAGE_ID", file=sys.stderr)
        return 2
    saved_env = os.environ.copy()
    state = Path(tempfile.mkdtemp(prefix="thunder_capacity_"))
    os.environ["LOG_DIR"] = str(state / "logs")
    session_dir = str(Path(args.session_dir).resolve() if args.session_dir else state / "sessions")
    os.environ["SESSION_DIR"] = session_dir
    loop: asyncio.AbstractEventLoop | None = None
    try:
        loop = _new_loop()
        asyncio.set_event_loop(loop)
        rt = _load_runtime()
        if args.session_dir:
            Path(session_dir).chmod(0o700)
            persist_secondary_sessions(sys.modules["Thunder.bot.clients"], session_dir)
        return loop.run_until_complete(amain(rt, args))
    except Exception as exc:
        print(f"benchmark failed: {type(exc).__name__}: {safe_text(str(exc))}", file=sys.stderr)
        return 1
    finally:
        if loop is not None:
            try:
                _shutdown_loop(loop)
            finally:
                asyncio.set_event_loop(None)
        _stop_logger(sys.modules.get("Thunder.utils.logger"))
        os.environ.clear()
        os.environ.update(saved_env)
        shutil.rmtree(state, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())

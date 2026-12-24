"""Start services or run --check; the public-URL probe needs a bound server."""

import asyncio
import glob
import importlib
import importlib.util
import os
import signal
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from typing import Any

# Parse --check before the Thunder imports, which validate config and may raise.
CHECK_ONLY = "--check" in sys.argv[1:]
VERBOSE = "--verbose" in sys.argv[1:] or CHECK_ONLY

# wzgram binds a client to the loop at creation, and Thunder.bot creates one on
# import, so the loop must exist first.
_LOOP_BACKEND: Any = None
LOOP: Any = None
for _backend_name in ("uvloop", "winloop"):
    try:
        _backend = importlib.import_module(_backend_name)
        LOOP = _backend.new_event_loop()
    except (ImportError, OSError, RuntimeError):
        continue
    _LOOP_BACKEND = _backend
    break
if LOOP is None:
    LOOP = asyncio.new_event_loop()
asyncio.set_event_loop(LOOP)
# Own the default executor so shutdown does not rely on the loop's helper thread.
DEFAULT_EXECUTOR = ThreadPoolExecutor(thread_name_prefix="thunder")
LOOP.set_default_executor(DEFAULT_EXECUTOR)

from aiohttp import web
from pyrogram import idle
from pyrogram.errors import MessageNotModified

from Thunder import __version__
from Thunder.utils.config_values import (
    ConfigError,
    render_config_error,
    resolve_config_file,
)

try:
    from Thunder.bot import StreamBot, multi_clients, work_loads
    from Thunder.bot.clients import (
        cleanup_abandoned_clients,
        cleanup_clients,
        close_client_storage,
        initialize_clients,
    )
    from Thunder.server import web_server
    from Thunder.server.stream_routes import (
        CONFIGURATION_STATUS_KEY,
        configuration_summary,
        refresh_configuration_summary,
        set_indexes_ok,
    )
    from Thunder.utils import preflight
    from Thunder.utils.bot_utils import drain_background_tasks
    from Thunder.utils.broadcast import drain_broadcast_tasks
    from Thunder.utils.channel_watch import watch_channel
    from Thunder.utils.commands import set_commands
    from Thunder.utils.database import db
    from Thunder.utils.flood_wait import (
        DEFAULT_MAX_FLOOD_WAIT_SECONDS,
        FLOOD_WAIT_ERRORS,
        with_flood_retry,
    )
    from Thunder.utils.keepalive import ping_server
    from Thunder.utils.logger import logger
    from Thunder.utils.messages import MSG_ADMIN_RESTART_DONE
    from Thunder.utils.rate_limiter import rate_limiter, request_executor
    from Thunder.utils.restart import (
        arm as arm_restart,
        cancel_restart,
        exec_restart,
        restart_requested,
    )
    from Thunder.utils.shortener import (
        begin_close_shortener,
        cancel_shortener_close,
        close_shortener,
    )
    from Thunder.vars import CORRECTIONS, Var
except ConfigError as config_error:
    _config_path = resolve_config_file()
    print(render_config_error(config_error, Path(_config_path).is_file(), _config_path), flush=True)
    raise SystemExit(1) from None


PLUGIN_PATH = str(Path(__file__).resolve().parent / "bot" / "plugins" / "*.py")
VERSION = __version__
_ON_HEROKU = bool(os.getenv("DYNO"))
# Fit cleanup inside Heroku's 30s SIGTERM-to-SIGKILL window.
# aiohttp waits up to 2 * shutdown_timeout (graceful, then post-cancel).
REQUEST_DRAIN_SECONDS = 4 if _ON_HEROKU else 25
WEB_SHUTDOWN_TIMEOUT = 3 if _ON_HEROKU else 12
REQUEST_CANCEL_SECONDS = 2 if _ON_HEROKU else 5
CLEANUP_BUDGET_SECONDS = 25 if _ON_HEROKU else 120
# Bound each step; non-daemon threads still join at interpreter exit.
SHUTDOWN_STEP_TIMEOUT = 1 if _ON_HEROKU else 30
# In-flight requests still need the DB while earlier steps drain.
DB_CLOSE_RESERVE_SECONDS = 2
# Reserve a bounded slot for closing the shortener session.
SHORTENER_CLOSE_SECONDS = 2
_SIGTERM_RECEIVED = False


def print_banner():
    banner = f"""
╔═══════════════════════════════════════════════════════════════════╗
║                                                                   ║
║   ████████╗██╗  ██╗██╗   ██╗███╗   ██╗██████╗ ███████╗██████╗     ║
║   ╚══██╔══╝██║  ██║██║   ██║████╗  ██║██╔══██╗██╔════╝██╔══██╗    ║
║      ██║   ███████║██║   ██║██╔██╗ ██║██║  ██║█████╗  ██████╔╝    ║
║      ██║   ██╔══██║██║   ██║██║╚██╗██║██║  ██║██╔══╝  ██╔══██╗    ║
║      ██║   ██║  ██║╚██████╔╝██║ ╚████║██████╔╝███████╗██║  ██║    ║
║      ╚═╝   ╚═╝  ╚═╝ ╚═════╝ ╚═╝  ╚═══╝╚═════╝ ╚══════╝╚═╝  ╚═╝    ║
║                                                                   ║
║                  File Streaming Bot v{VERSION}                        ║
╚═══════════════════════════════════════════════════════════════════╝
"""
    print(banner)


def schedule_index_ensure(status: dict) -> asyncio.Task[bool]:
    task = asyncio.create_task(
        db.ensure_indexes(
            raise_on_error=False,
            on_failure=lambda: set_indexes_ok(status, False),
        ),
        name="ensure_database_indexes"
    )

    def _log_index_failure(done_task: asyncio.Task) -> None:
        try:
            created_indexes = done_task.result()
            if created_indexes:
                print("   ✓ Database indexes ensured.")
            else:
                print("   ▶ Database indexes could not be ensured during startup.")
            set_indexes_ok(status, bool(created_indexes))
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"Background database index ensure failed: {type(e).__name__}")
            set_indexes_ok(status, False)

    task.add_done_callback(_log_index_failure)
    return task


async def import_plugins(report: preflight.Report) -> int:
    """Load the plugins; a broken one degrades readiness but keeps existing links working."""
    print("╠════════════════════ IMPORTING PLUGINS ════════════════════╣")
    plugins = sorted(glob.glob(PLUGIN_PATH))
    if not plugins:
        print("   ▶ No plugins found to import!")
        return 0

    success_count = 0
    failed_plugins = []

    for file_path in plugins:
        try:
            plugin_path = Path(file_path)
            plugin_name = plugin_path.stem
            import_path = f"Thunder.bot.plugins.{plugin_name}"

            spec = importlib.util.spec_from_file_location(
                import_path, plugin_path
            )
            if spec is None or spec.loader is None:
                logger.error(f"Invalid plugin specification for {plugin_name}")
                failed_plugins.append(plugin_name)
                continue

            module = importlib.util.module_from_spec(spec)
            sys.modules[import_path] = module
            spec.loader.exec_module(module)
            success_count += 1

        except Exception as e:
            plugin_name = Path(file_path).stem
            logger.error(f"   ✖ Failed to import plugin {plugin_name}: {e}", exc_info=True)
            failed_plugins.append(plugin_name)

    print(
        f"   ▶ Total: {len(plugins)} | Success: {success_count} | "
        f"Failed: {len(failed_plugins)}"
    )
    if failed_plugins:
        print(f"   ▶ Failed plugins: {', '.join(failed_plugins)}")
        for name in failed_plugins:
            report.add(
                preflight.WARN,
                f"⚠ Plugin {name} could not be loaded; its commands are unavailable. See the log.")

    # Registration is scheduled on the loop; let it finish before updates can arrive.
    await asyncio.sleep(0)
    return success_count


async def notify_owner(message: str) -> None:
    """Send through the primary bot, which is guaranteed to know the owner."""
    if not Var.OWNER_ID:
        return
    await with_flood_retry(
        lambda: StreamBot.send_message(Var.OWNER_ID, message),
        attempts=3,
    )


async def _close_shortener_cleanup() -> None:
    try:
        await close_shortener()
    except Exception as e:
        logger.error(f"Error during shortener cleanup: {e}", exc_info=True)


async def _cleanup_services(resources: dict) -> None:
    """Release every resource created during startup, on every exit path."""
    interrupted = False
    deferred_fatal: BaseException | None = None
    loop = asyncio.get_running_loop()
    deadline = loop.time() + CLEANUP_BUDGET_SECONDS

    def remaining() -> float:
        return max(0.0, deadline - loop.time())

    def remaining_for_work() -> float:
        return max(0.0, remaining() - DB_CLOSE_RESERVE_SECONDS - SHORTENER_CLOSE_SECONDS)

    async def wait_for_task(task, seconds: float) -> bool:
        nonlocal interrupted
        loop = asyncio.get_running_loop()
        deadline = loop.time() + seconds
        while True:
            wait_left = deadline - loop.time()
            if wait_left <= 0:
                return False
            try:
                done, _pending = await asyncio.wait({task}, timeout=wait_left)
                return task in done
            except KeyboardInterrupt:
                interrupted = True
                task.cancel()

    async def step(name: str, operation, *, reserve_db: bool = False, limit: float | None = None):
        # One failed or cancelled cleanup step must not skip the remaining ones.
        nonlocal interrupted
        if limit is None:
            limit = max(remaining(), 1.0) if reserve_db else remaining_for_work()
        if limit <= 0:
            logger.warning(f"Cleanup budget exhausted before {name}; skipping")
            return
        try:
            await asyncio.wait_for(operation(), timeout=limit)
        except TimeoutError:
            logger.warning(f"{name} timed out during cleanup; continuing")
        except asyncio.CancelledError:
            logger.warning(f"{name} was cancelled during cleanup; continuing")
        except KeyboardInterrupt as e:
            interrupted = True
            logger.error(f"Error during {name}: {e}", exc_info=True)
        except Exception as e:
            logger.error(f"Error during {name}: {e}", exc_info=True)

    async def close_database():
        await db.close()
        print("   ✓ Database connection closed")

    app_runner = resources.get("app_runner")
    if app_runner is not None:
        await step(
            "web server cleanup",
            app_runner.cleanup,
            limit=min(WEB_SHUTDOWN_TIMEOUT * 2, remaining_for_work()),
        )

    prewarm = resources.get("prewarm")
    if prewarm is not None:
        prewarm.cancel()
        await step(
            "prewarm cleanup",
            prewarm.aclose,
            limit=min(REQUEST_CANCEL_SECONDS, remaining_for_work()),
        )

    background_tasks = resources.get("background_tasks", [])
    await step("rate limiter shutdown", rate_limiter.shutdown)
    for task in background_tasks:
        if task.get_name() != "request_executor_task" or task.done():
            continue
        drain_limit = min(REQUEST_DRAIN_SECONDS, remaining_for_work())
        if drain_limit <= 0 or not await wait_for_task(task, drain_limit):
            logger.warning("Request executor did not drain within %.1f seconds", max(0.0, drain_limit))
            task.cancel()
            cancel_limit = min(REQUEST_CANCEL_SECONDS, remaining_for_work())
            if cancel_limit <= 0 or not await wait_for_task(task, cancel_limit):
                logger.error("Request executor did not stop after cancellation; continuing cleanup")
                continue
        try:
            task.result()
        except asyncio.CancelledError:
            pass
        except KeyboardInterrupt as e:
            interrupted = True
            logger.error(f"Request executor was interrupted during shutdown: {e}", exc_info=True)
        except Exception as e:
            logger.error(f"Request executor failed during shutdown: {e}", exc_info=True)

    other_tasks = [
        task for task in background_tasks
        if not task.done() and task.get_name() != "request_executor_task"
    ]
    for task in other_tasks:
        task.cancel()
    if other_tasks:
        cancel_deadline = loop.time() + min(REQUEST_CANCEL_SECONDS, remaining_for_work())
        pending_others = set(other_tasks)
        while pending_others:
            wait_left = cancel_deadline - loop.time()
            if wait_left <= 0:
                break
            try:
                done, pending_others = await asyncio.wait(pending_others, timeout=wait_left)
            except KeyboardInterrupt:
                interrupted = True
                for task in pending_others:
                    task.cancel()
                continue
            for task in done:
                try:
                    task.result()
                except asyncio.CancelledError:
                    pass
                except KeyboardInterrupt as e:
                    interrupted = True
                    logger.error(f"Background task {task.get_name()} was interrupted: {e}", exc_info=True)
                except Exception as e:
                    logger.error(f"Error stopping background task {task.get_name()}: {e}", exc_info=True)
                except BaseException as e:
                    logger.error(f"Background task {task.get_name()} exited fatally: {e}", exc_info=True)
                    if deferred_fatal is None:
                        deferred_fatal = e
        for task in pending_others:
            logger.error(f"Background task {task.get_name()} did not stop after cancellation")

    await step("broadcast task cleanup", drain_broadcast_tasks)
    await step(
        "background task cleanup",
        lambda: drain_background_tasks(min(REQUEST_DRAIN_SECONDS, remaining_for_work())),
    )
    await step("client cleanup", cleanup_clients)

    # Early failures happen before the primary is added to multi_clients.
    if (getattr(StreamBot, "is_initialized", False)
            or getattr(StreamBot, "is_connected", False)):
        async def stop_primary():
            last_error = None
            for _attempt in range(2):
                try:
                    await with_flood_retry(
                        lambda: StreamBot.stop(),
                        max_wait=min(DEFAULT_MAX_FLOOD_WAIT_SECONDS, remaining_for_work()),
                    )
                except (asyncio.CancelledError, *FLOOD_WAIT_ERRORS):
                    raise
                except (KeyboardInterrupt, Exception) as exc:
                    last_error = exc
                else:
                    last_error = None
                if not (getattr(StreamBot, "is_initialized", False)
                        or getattr(StreamBot, "is_connected", False)):
                    return
            if last_error is not None:
                raise last_error
            raise RuntimeError("primary client remained connected after stop retries")

        await step("primary client cleanup", stop_primary)

    # Failed load_session() or connect() calls can leave SQLiteStorage's thread open.
    if getattr(getattr(StreamBot, "storage", None), "conn", None) is not None:
        await step("primary storage cleanup", lambda: close_client_storage(StreamBot))

    begin_close_shortener()
    shortener_task = asyncio.create_task(_close_shortener_cleanup(), name="shortener_cleanup_task")
    shortener_timeout = min(
        SHORTENER_CLOSE_SECONDS, max(remaining() - DB_CLOSE_RESERVE_SECONDS, 0.0)
    )
    if not await wait_for_task(shortener_task, shortener_timeout):
        logger.warning("Shortener cleanup timed out during cleanup; continuing")
    await step("database cleanup", close_database, reserve_db=True)
    # Drain the shared close task within a bounded window before the loop closes.
    if not shortener_task.done():
        shortener_task.cancel()
    close_task = cancel_shortener_close()
    pending = {shortener_task} if not shortener_task.done() else set()
    if close_task is not None and not close_task.done():
        pending.add(close_task)
    if pending:
        wait_left = remaining()
        if wait_left > 0:
            _, unfinished = await asyncio.wait(pending, timeout=wait_left)
        else:
            unfinished = pending
        if unfinished:
            logger.warning("Shortener close task did not finish before cleanup deadline")
    for task in (shortener_task, close_task):
        if task is not None and task.done() and not task.cancelled():
            exc = task.exception()
            if exc is not None:
                logger.debug(f"Shortener close task ended with error during shutdown: {exc}")

    if interrupted:
        raise KeyboardInterrupt
    if deferred_fatal is not None:
        raise deferred_fatal


async def cleanup_services(resources: dict) -> None:
    """Finish safe teardown even if the caller is cancelled or interrupted again."""
    cleanup_task = asyncio.create_task(_cleanup_services(resources), name="service_cleanup_task")
    cancelled = False
    interrupted = False
    while not cleanup_task.done():
        try:
            await asyncio.shield(cleanup_task)
        except asyncio.CancelledError:
            cancelled = True
        except KeyboardInterrupt:
            interrupted = True
    try:
        cleanup_task.result()
    except BaseException as exc:
        if cancelled:
            if not isinstance(exc, asyncio.CancelledError):
                logger.error(f"Unexpected error during cancelled cleanup: {exc}", exc_info=True)
            raise asyncio.CancelledError from None
        raise
    if interrupted:
        raise KeyboardInterrupt
    if cancelled:
        raise asyncio.CancelledError


def start_prewarm() -> preflight.Prewarm:
    return preflight.Prewarm(
        db,
        Var.SHORTEN_TOKEN_LINKS or Var.SHORTEN_MEDIA_LINKS,
        Var.URL_SHORTENER_SITE,
        Var.URL_SHORTENER_API_KEY,
    )


async def _connect_primary():
    """Connect the primary client, retrying one Telegram rate limit per call."""
    await with_flood_retry(lambda: StreamBot.start())

    bot_info = getattr(StreamBot, "me", None)
    if bot_info is None:
        bot_info = await with_flood_retry(lambda: StreamBot.get_me())
        StreamBot.me = bot_info
    return bot_info


async def start_secondary_clients(
    base_report: preflight.Report,
    summary: dict,
    *,
    should_log=lambda: True,
) -> None:
    """Start secondary clients after the port is bound; the primary serves meanwhile."""
    secondary_report = preflight.Report()
    aborted = False
    try:
        try:
            await initialize_clients(secondary_report)
        except (asyncio.CancelledError, KeyboardInterrupt, GeneratorExit):
            aborted = True
            raise
        except BaseException as e:
            # A broken secondary must not take the already-serving bot down.
            logger.error(f"   ✖ Secondary client initialization failed: {e}", exc_info=True)
            secondary_report.add("fail", "✖ Secondary client initialization could not finish; see the log.")
            await cleanup_abandoned_clients()
    finally:
        if not aborted and secondary_report.results:
            base_report.extend(secondary_report.results)
            refresh_configuration_summary(summary, base_report)
            if should_log() and (VERBOSE or secondary_report.warnings or secondary_report.failures):
                # The bot is already serving, so failures need a fix and a restart, not a crash.
                logger.info(secondary_report.render(verbose=VERBOSE, corrections=(), diagnostic=True))


async def check_configuration_only():
    report = preflight.Report()
    prewarm = start_prewarm()

    try:
        try:
            await _connect_primary()
        except Exception as e:
            msg = preflight.classify_auth_error(e)
            if msg is not None:
                report.add("fail", msg)
            else:
                logger.error(f"Configuration check could not connect to Telegram: {e}", exc_info=True)
                report.add("fail", f"✖ Could not connect to Telegram ({type(e).__name__}: {e}).\n"
                                   "  Check BOT_TOKEN, API_ID and API_HASH, then try again.")
        else:
            try:
                await preflight.verify_configuration(report, prewarm=prewarm, reuse_me=True)
                await preflight.collect_shortener_prewarm(prewarm, report)
            except Exception as e:
                logger.error(f"Configuration preflight aborted: {e}", exc_info=True)
                report.add("fail", "✖ Configuration preflight could not finish; see the log.")
            else:
                if not report.failures:
                    try:
                        await initialize_clients(report)
                    except (asyncio.CancelledError, KeyboardInterrupt, GeneratorExit):
                        raise
                    except BaseException as e:
                        logger.error(f"Secondary client initialization aborted: {e}", exc_info=True)
                        report.add("fail", "✖ Secondary client initialization could not finish; see the log.")
    finally:
        await prewarm.aclose()

    logger.info(report.render(verbose=VERBOSE, corrections=CORRECTIONS))
    raise SystemExit(1 if report.failures else 0)


async def _collect_shortener_results(prewarm, report):
    try:
        results = await preflight.collect_shortener_prewarm(prewarm, report)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.error(f"Shortener preflight failed: {type(e).__name__}")
        return None
    return results


def _log_shortener_warnings(results) -> None:
    for status, text in results or ():
        if status != preflight.OK:
            logger.warning(f"   {text.splitlines()[0]}")


async def record_shortener_probe(
    prewarm: preflight.Prewarm,
    report,
    summary: dict,
    *,
    should_log=lambda: True,
) -> None:
    """Record the prewarmed shortener result without delaying startup."""
    results = await _collect_shortener_results(prewarm, report)
    if results is None:
        return
    refresh_configuration_summary(summary, report)
    if should_log():
        _log_shortener_warnings(results)


async def _handle_restart_message() -> None:
    restart_message_data = await db.get_restart_message()
    if not restart_message_data:
        return
    try:
        try:
            await with_flood_retry(lambda: StreamBot.edit_message_text(
                chat_id=restart_message_data["chat_id"],
                message_id=restart_message_data["message_id"],
                text=MSG_ADMIN_RESTART_DONE,
            ))
        except MessageNotModified:
            pass
        await db.delete_restart_message(restart_message_data["message_id"])
    except Exception as e:
        logger.error(f"Error processing restart message: {e}", exc_info=True)


async def start_services():
    """Start services and guarantee common cleanup on every exit path."""
    resources = {"app_runner": None, "background_tasks": []}
    try:
        return await _start_services(resources)
    finally:
        # A shutdown someone else asked for must not turn into a restart.
        arm_restart(None)
        await cleanup_services(resources)


async def _start_services(resources: dict):
    start_time = time.monotonic()

    if CHECK_ONLY:
        return await check_configuration_only()

    print_banner()
    print("╔════════════════ INITIALIZING BOT SERVICES ════════════════╗")

    if Var.SLEEP_THRESHOLD >= DEFAULT_MAX_FLOOD_WAIT_SECONDS:
        logger.warning(
            f"SLEEP_THRESHOLD is {Var.SLEEP_THRESHOLD}, so long Telegram waits cannot be limited. Set it to 30.")
    report = preflight.Report()
    prewarm = start_prewarm()
    resources["prewarm"] = prewarm
    # Updates arrive as soon as the client connects and are dropped while no handler exists.
    await import_plugins(report)
    print("   ▶ Starting Telegram Bot initialization...")
    try:
        bot_info = await _connect_primary()
    except ConfigError:
        raise
    except Exception as e:
        msg = preflight.classify_auth_error(e)
        if msg is not None:
            report.add("fail", msg)
            logger.info(report.render(verbose=VERBOSE, corrections=CORRECTIONS))
            raise SystemExit(1) from None
        logger.error(
            f"   ✖ Failed to initialize Telegram Bot: {e}", exc_info=True
        )
        print(f"   ✖ Telegram initialization failed ({type(e).__name__}: {e}).")
        print("     Check BOT_TOKEN, API_ID and API_HASH, then start again.")
        raise SystemExit(1) from None

    try:
        await preflight.verify_configuration(report, prewarm=prewarm, reuse_me=True)
    except Exception as e:
        logger.error(f"   ✖ Configuration preflight failed: {e}", exc_info=True)
        report.add("fail", "✖ Configuration preflight could not finish; see the log.")
        logger.info(report.render(verbose=VERBOSE, corrections=CORRECTIONS))
        raise SystemExit(1) from None

    if report.failures:
        logger.info(report.render(verbose=VERBOSE, corrections=CORRECTIONS))
        raise SystemExit(1)

    shortener_pending = not prewarm.shortener_task.done()
    if not shortener_pending:
        await _collect_shortener_results(prewarm, report)
    summary = configuration_summary(report)
    report_rendered = False

    if shortener_pending:
        resources["background_tasks"].append(asyncio.create_task(
            record_shortener_probe(
                prewarm, report, summary, should_log=lambda: report_rendered
            ),
            name="shortener_probe_task",
        ))

    # Make the primary client routable before binding so requests never hit 503.
    multi_clients[0] = StreamBot
    work_loads.setdefault(0, 0)

    # Heroku kills a web dyno that has not bound $PORT within 60 seconds (R10), and
    # every in-memory secondary client pays for a fresh Telegram handshake: bind
    # first, then start the secondaries in the background while the primary serves.
    print("   ▶ Starting Web Server initialization...")
    try:
        app = await web_server()
        # Set before the runner starts: changing app state afterwards is deprecated.
        app[CONFIGURATION_STATUS_KEY] = summary
        # shutdown_timeout belongs on AppRunner, not TCPSite, where the kwarg is deprecated.
        app_runner = web.AppRunner(
            app,
            handler_cancellation=True,
            shutdown_timeout=WEB_SHUTDOWN_TIMEOUT,
        )
        resources["app_runner"] = app_runner
        await app_runner.setup()
        bind_address = Var.BIND_ADDRESS
        site = web.TCPSite(app_runner, bind_address, Var.PORT)
        await site.start()
    except Exception as e:
        logger.error(f"   ✖ Failed to start Web Server: {e}", exc_info=True)
        logger.info(report.render(verbose=VERBOSE, corrections=CORRECTIONS))
        raise SystemExit(1) from None

    resources["background_tasks"].append(asyncio.create_task(
        start_secondary_clients(report, summary, should_log=lambda: report_rendered),
        name="secondary_clients_task",
    ))

    async def set_commands_and_report() -> None:
        if await set_commands():
            print("   ✓ Bot commands set successfully.")
        elif Var.SET_COMMANDS:
            print("   ▶ Bot commands could not be set. See the log.")

    try:
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(set_commands_and_report(), name="set_commands_task")
            tasks.create_task(_handle_restart_message(), name="restart_message_task")
            url_task = tasks.create_task(
                preflight.check_public_url(Var.URL, bot_info.username),
                name="public_url_check_task",
            )
        resources["background_tasks"].append(schedule_index_ensure(summary))
        url_results = url_task.result()
        report.extend(url_results)
        refresh_configuration_summary(summary, report)
        report_rendered = True
        logger.info(report.render(verbose=VERBOSE, corrections=CORRECTIONS))
        for status, text in url_results:
            if status != preflight.OK:
                print(f"   {text.splitlines()[0]}")
            else:
                print(f"   ✓ {text}")
    except Exception as e:
        logger.error(
            f"   ✖ Failed to initialize Telegram Bot: {e}", exc_info=True
        )
        raise SystemExit(1) from None

    print("   ▶ Starting Request Executor initialization...")
    try:
        request_executor_task = asyncio.create_task(
            request_executor(), name="request_executor_task"
        )
        resources["background_tasks"].append(request_executor_task)
        print("   ✓ Request executor service started")
    except Exception as e:
        logger.error(
            f"   ✖ Failed to start request executor: {e}", exc_info=True
        )
        raise SystemExit(1) from None

    try:
        keepalive_task = asyncio.create_task(
            ping_server(), name="keepalive_task"
        )
        resources["background_tasks"].append(keepalive_task)
        print("   ✓ Keep-alive service started")
        channel_watch_task = None
        if Var.CHANNEL_WATCH_INTERVAL > 0:
            channel_watch_task = asyncio.create_task(
                watch_channel(
                    notify=notify_owner,
                    probe=partial(preflight.probe_storage_channel,
                                  StreamBot, db, Var.BIN_CHANNEL),
                    interval_seconds=Var.CHANNEL_WATCH_INTERVAL,
                ),
                name="channel_watch_task",
            )
            resources["background_tasks"].append(channel_watch_task)

    except Exception as e:
        logger.error(f"   ✖ Failed to start background services: {e}", exc_info=True)
        logger.info(report.render(verbose=VERBOSE, corrections=CORRECTIONS))
        raise SystemExit(1) from None

    elapsed_time = time.monotonic() - start_time
    print("╠═══════════════════════════════════════════════════════════╣")
    print(f"   ▶ Bot Name: {bot_info.first_name}")
    print(f"   ▶ Username: @{bot_info.username}")
    print(f"   ▶ Links: {Var.URL}")
    print(f"   ▶ Server: {bind_address}:{Var.PORT}")
    print(f"   ▶ Startup Time: {elapsed_time:.2f} seconds")
    print("╚═══════════════════════════════════════════════════════════╝")
    print("   ▶ Bot is now running! Press CTRL+C to stop.")

    try:
        await idle()
    finally:
        print("   ▶ Shutting down services...")


def _shutdown_default_executor(executor: Any, timeout: float) -> None:
    """Join executor threads within one timeout; late workers never touch the loop."""
    if executor is None:
        return
    finished = threading.Event()
    errors: list[BaseException] = []

    def shutdown() -> None:
        try:
            executor.shutdown(wait=True)
        except BaseException as exc:
            errors.append(exc)
        finally:
            finished.set()

    thread = threading.Thread(target=shutdown, name="executor_shutdown", daemon=True)
    thread.start()
    if not finished.wait(timeout):
        return
    thread.join()
    if errors:
        raise errors[0]


def _close_loop(
    loop: asyncio.AbstractEventLoop, executor: ThreadPoolExecutor | None = None
) -> None:
    """Join async generators and executor threads before closing the loop."""
    if loop.is_closed():
        return
    if executor is None:
        # Fallback for non-LOOP loops in tests/embeds.
        executor = DEFAULT_EXECUTOR if loop is LOOP else getattr(loop, "_default_executor", None)
    steps: tuple[tuple[str, Any], ...] = (
        (
            "async generator shutdown",
            lambda: loop.run_until_complete(
                asyncio.wait_for(loop.shutdown_asyncgens(), timeout=SHUTDOWN_STEP_TIMEOUT)
            ),
        ),
        (
            "default executor shutdown",
            lambda: _shutdown_default_executor(executor, SHUTDOWN_STEP_TIMEOUT),
        ),
        # uvloop#777: close() can still block on a stalled resolver; it is synchronous C code.
        ("event loop close", loop.close),
    )
    for label, action in steps:
        try:
            action()
        except (KeyboardInterrupt, asyncio.CancelledError):
            pass
        except Exception as e:
            logger.error(f"Error during {label}: {e}", exc_info=True)


def _cancel_and_drain(task) -> None:
    """Cancel the main task and let its cleanup finish before loop shutdown."""
    if task is None or task.done():
        return
    task.cancel()
    while not task.done():
        try:
            LOOP.run_until_complete(task)
        except KeyboardInterrupt:
            # A second Ctrl+C must not strand the same cleanup half-finished.
            task.cancel()
        except (asyncio.CancelledError, SystemExit):
            break
        except Exception as e:
            logger.error(f"Error while draining startup shutdown: {e}", exc_info=True)
            break


def _install_sigterm_handler(loop: asyncio.AbstractEventLoop, task: asyncio.Task):
    """Cancel the main task once on SIGTERM so cleanup runs within container grace time."""
    if not hasattr(signal, "SIGTERM") or task is None:
        return None
    previous = signal.getsignal(signal.SIGTERM)
    triggered = False

    def _handle_sigterm(_signum, _frame):
        nonlocal triggered
        global _SIGTERM_RECEIVED
        cancel_restart()
        if not triggered and not task.done():
            triggered = True
            _SIGTERM_RECEIVED = True
            loop.call_soon_threadsafe(task.cancel)

    signal.signal(signal.SIGTERM, _handle_sigterm)
    return previous


def _handle_sigint(signum, frame):
    cancel_restart()
    signal.default_int_handler(signum, frame)


def _stop_for_restart(task: asyncio.Task, handlers: dict[signal.Signals, Any]) -> None:
    """Take the signals back from idle(), so a stop signal can still cancel the restart."""
    for signum, handler in handlers.items():
        signal.signal(signum, handler)
    task.cancel()


if __name__ == "__main__":
    main_task = None
    previous_sigterm = None
    try:
        main_task = LOOP.create_task(start_services())
        previous_sigterm = _install_sigterm_handler(LOOP, main_task)
        signal.signal(signal.SIGINT, _handle_sigint)
        arm_restart(partial(_stop_for_restart, main_task, {
            signum: signal.getsignal(signum) for signum in (signal.SIGINT, signal.SIGTERM)}))
        LOOP.run_until_complete(main_task)
    except asyncio.CancelledError:
        if _SIGTERM_RECEIVED:
            print("   ▶ Bot stopped on SIGTERM.")
    except KeyboardInterrupt:
        _cancel_and_drain(main_task)
        print("╔═══════════════════════════════════════════════════════════╗")
        print("║                   Bot stopped by user (CTRL+C)            ║")
        print("╚═══════════════════════════════════════════════════════════╝")
    except SystemExit:
        raise
    except Exception as e:
        logger.error(f"An unexpected error occurred: {e}", exc_info=True)
        raise SystemExit(1) from None
    finally:
        if previous_sigterm is not None:
            signal.signal(signal.SIGTERM, previous_sigterm)
        _cancel_and_drain(main_task)
        _close_loop(LOOP)

    if restart_requested():
        print("   ▶ Restarting...", flush=True)
        try:
            exec_restart()
        except OSError as e:
            print(f"   ✖ Could not restart ({type(e).__name__}: {e}). Start the bot again.", flush=True)
            raise SystemExit(1) from None

"""Startup cleanup must cover early failures, cancellation, and live tasks."""
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

PREWARM_STUB = r'''
class DoneAwaitable:
    def __await__(self):
        if False:
            yield
        return []

    def done(self):
        return True

class Prewarm:
    def __init__(self):
        self.shortener_task = DoneAwaitable()

    def cancel(self):
        pass

    async def aclose(self):
        return None
'''


def run_probe(source):
    result = subprocess.run(
        [sys.executable, "-c", PREWARM_STUB + source],
        cwd=REPO,
        env=os.environ.copy(),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "CLEANUP_OK" in result.stdout, result.stdout


def test_cleanup_cancels_tasks_and_closes_every_resource():
    run_probe(r'''
import asyncio
from types import SimpleNamespace
import Thunder.__main__ as entry

calls = []

class Runner:
    async def cleanup(self):
        calls.append("runner")

class Client:
    is_initialized = False
    is_connected = True

    async def stop(self):
        calls.append("primary")
        self.is_initialized = False
        self.is_connected = False

async def cleanup_clients():
    calls.append("clients")

async def shutdown():
    calls.append("limiter")

async def close():
    calls.append("database")

async def close_shortener():
    calls.append("shortener")

entry.rate_limiter.shutdown = shutdown
entry.cleanup_clients = cleanup_clients
entry.close_shortener = close_shortener
entry.db.close = close
entry.StreamBot = Client()

async def worker():
    try:
        await asyncio.Event().wait()
    except asyncio.CancelledError:
        calls.append("task")
        raise

async def main():
    task = asyncio.create_task(worker(), name="keepalive_task")
    await asyncio.sleep(0)
    await entry.cleanup_services({"app_runner": Runner(), "background_tasks": [task]})
    assert calls == ["runner", "limiter", "task", "clients", "primary", "shortener", "database"], calls
    assert task.cancelled()
    print("CLEANUP_OK")

entry.LOOP.run_until_complete(main())
from Thunder.utils.logger import listener
listener.stop()
entry.LOOP.close()
''')


def test_a_failed_primary_stop_retry_does_not_skip_database_cleanup():
    run_probe(r'''
import asyncio
from pyrogram.errors import FloodWait
import Thunder.__main__ as entry

calls = []

class Client:
    is_initialized = True

    async def stop(self):
        calls.append("stop")
        if calls.count("stop") == 1:
            raise FloodWait(value=0)
        raise RuntimeError("stop failed")

async def no_sleep(_seconds):
    return None

async def cleanup_clients():
    calls.append("clients")

async def shutdown():
    calls.append("limiter")

async def close():
    calls.append("database")

entry.StreamBot = Client()
entry.asyncio.sleep = no_sleep
entry.cleanup_clients = cleanup_clients
entry.rate_limiter.shutdown = shutdown
entry.db.close = close

entry.LOOP.run_until_complete(entry.cleanup_services({"app_runner": None, "background_tasks": []}))
assert calls == ["limiter", "clients", "stop", "stop", "stop", "database"], calls
from Thunder.utils.logger import listener
listener.stop()
entry.LOOP.close()
print("CLEANUP_OK")
''')


def test_primary_stop_does_not_nest_flood_wait_retries():
    run_probe(r'''
from pyrogram.errors import FloodWait
import Thunder.__main__ as entry

calls = []

class Client:
    is_initialized = True

    async def stop(self):
        calls.append("stop")
        raise FloodWait(value=0)

async def no_sleep(_seconds):
    return None

async def noop():
    return None

entry.StreamBot = Client()
entry.asyncio.sleep = no_sleep
entry.cleanup_clients = noop
entry.rate_limiter.shutdown = noop
entry.db.close = noop

entry.LOOP.run_until_complete(entry.cleanup_services({"app_runner": None, "background_tasks": []}))
assert calls == ["stop", "stop"], calls
from Thunder.utils.logger import listener
listener.stop()
entry.LOOP.close()
print("CLEANUP_OK")
''')


def test_an_early_start_failure_still_closes_clients_and_database():
    run_probe(r'''
import asyncio
import Thunder.__main__ as entry

calls = []

class Client:
    is_initialized = False

    async def start(self):
        raise RuntimeError("telegram unavailable")

async def cleanup_clients():
    calls.append("clients")

async def shutdown():
    calls.append("limiter")

async def close():
    calls.append("database")

entry.CHECK_ONLY = False
entry.StreamBot = Client()
entry.cleanup_clients = cleanup_clients
entry.rate_limiter.shutdown = shutdown
entry.db.close = close


entry.start_prewarm = lambda: Prewarm()

try:
    entry.LOOP.run_until_complete(entry.start_services())
except SystemExit as exc:
    assert exc.code == 1
else:
    raise AssertionError("startup should fail")

assert calls == ["limiter", "clients", "database"], calls
from Thunder.utils.logger import listener
listener.stop()
entry.LOOP.close()
print("CLEANUP_OK")
''')


def test_early_primary_failure_cancels_prewarm_tasks_before_database_close():
    run_probe(r'''
import asyncio
import Thunder.__main__ as entry

calls = []

class Prewarm:
    def __init__(self):
        self.tasks = []

    def cancel(self):
        for task in self.tasks:
            if not task.done():
                task.cancel()

    async def aclose(self):
        calls.append("prewarm")
        await asyncio.gather(*self.tasks, return_exceptions=True)

class Client:
    async def start(self):
        raise RuntimeError("telegram unavailable")

async def cleanup_clients():
    calls.append("clients")

async def shutdown():
    calls.append("limiter")

async def close():
    calls.append("database")

entry.CHECK_ONLY = False
entry.StreamBot = Client()
entry.cleanup_clients = cleanup_clients
entry.rate_limiter.shutdown = shutdown
entry.db.close = close

async def slow_probe():
    try:
        await asyncio.Event().wait()
    finally:
        calls.append("probe_cancelled")

async def main():
    prewarm = Prewarm()
    prewarm.tasks.append(asyncio.create_task(slow_probe(), name="prewarm_database"))
    entry.start_prewarm = lambda: prewarm
    try:
        await entry.start_services()
    except SystemExit as exc:
        assert exc.code == 1
    else:
        raise AssertionError("startup should fail")
    assert calls[0] == "prewarm", calls
    assert "probe_cancelled" in calls, calls
    assert calls[-1] == "database", calls
    assert prewarm.tasks[0].done() and prewarm.tasks[0].cancelled()
    print("CLEANUP_OK")

entry.LOOP.run_until_complete(main())
from Thunder.utils.logger import listener
listener.stop()
entry.LOOP.close()
''')


def test_prewarm_cleanup_is_bounded_before_database_close():
    run_probe(r'''
import asyncio
import Thunder.__main__ as entry

calls = []

class StubbornPrewarm:
    def cancel(self):
        calls.append("cancel")

    async def aclose(self):
        calls.append("prewarm")
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            calls.append("prewarm_cancelled")
            raise

async def noop():
    return None

async def close():
    calls.append("database")

entry.CLEANUP_BUDGET_SECONDS = 1.0
entry.DB_CLOSE_RESERVE_SECONDS = 0.2
entry.SHORTENER_CLOSE_SECONDS = 0.1
entry.REQUEST_CANCEL_SECONDS = 0.05
entry.StreamBot = type("Client", (), {"is_initialized": False, "is_connected": False})()
entry.rate_limiter.shutdown = noop
entry.cleanup_clients = noop
entry.db.close = close

async def main():
    await entry.cleanup_services({
        "app_runner": None,
        "background_tasks": [],
        "prewarm": StubbornPrewarm(),
    })
    assert calls == ["cancel", "prewarm", "prewarm_cancelled", "database"], calls

entry.LOOP.run_until_complete(main())
from Thunder.utils.logger import listener
listener.stop()
entry.LOOP.close()
print("CLEANUP_OK")
''')


def test_failed_index_build_marks_the_summary_degraded():
    run_probe(r'''
import asyncio
import Thunder.__main__ as entry
from Thunder.server.stream_routes import configuration_summary
from Thunder.utils import preflight

summary = configuration_summary(preflight.Report())
assert summary["ready"] is True
assert summary["degraded"] is False
assert summary["indexes_ok"] is None

async def failing_indexes(**kwargs):
    return False

entry.db.ensure_indexes = failing_indexes

async def main():
    task = entry.schedule_index_ensure(summary)
    assert await task is False
    await asyncio.sleep(0)
    assert summary["ready"] is False, summary
    assert summary["degraded"] is True, summary
    assert summary["indexes_ok"] is False, summary

entry.LOOP.run_until_complete(main())
from Thunder.utils.logger import listener
listener.stop()
entry.LOOP.close()
print("CLEANUP_OK")
''')


def test_first_index_failure_degrades_summary_before_remaining_builds_finish():
    run_probe(r'''
import asyncio
import Thunder.__main__ as entry
from Thunder.server.stream_routes import configuration_summary
from Thunder.utils import preflight

summary = configuration_summary(preflight.Report())
release = asyncio.Event()

async def slow_indexes(**kwargs):
    on_failure = kwargs.get("on_failure")
    if on_failure is not None:
        on_failure()
    await release.wait()
    return False

entry.db.ensure_indexes = slow_indexes

async def main():
    task = entry.schedule_index_ensure(summary)
    for _ in range(10):
        await asyncio.sleep(0)
        if summary["indexes_ok"] is False:
            break
    assert summary["indexes_ok"] is False, summary
    assert summary["ready"] is False, summary
    assert summary["degraded"] is True, summary
    assert not task.done()
    release.set()
    assert await task is False

entry.LOOP.run_until_complete(main())
from Thunder.utils.logger import listener
listener.stop()
entry.LOOP.close()
print("CLEANUP_OK")
''')


def test_shortener_probe_warning_marks_summary_degraded():
    run_probe(r'''
import Thunder.__main__ as entry
from Thunder.server.stream_routes import configuration_summary
from Thunder.utils import preflight

summary = configuration_summary(preflight.Report())
report = preflight.Report()
warnings = []

class Prewarm:
    def __init__(self):
        self.shortener_task = self._result()

    async def _result(self):
        return [(preflight.WARN, "⚠ URL_SHORTENER_SITE: check failed (the provider did not answer in time).")]

entry.logger.warning = lambda text: warnings.append(text)
entry.LOOP.run_until_complete(entry.record_shortener_probe(Prewarm(), report, summary))
assert summary["warnings"] == 1, summary
assert summary["ready"] is False, summary
assert summary["degraded"] is True, summary
assert len(warnings) == 1 and "URL_SHORTENER_SITE" in warnings[0], warnings
from Thunder.utils.logger import listener
listener.stop()
entry.LOOP.close()
print("CLEANUP_OK")
''')


def test_completed_shortener_warning_degrades_summary_and_logs_once():
    run_probe(r'''
import asyncio
from types import SimpleNamespace
import Thunder.__main__ as entry
from Thunder.server.stream_routes import CONFIGURATION_STATUS_KEY
from Thunder.utils import preflight

report_logs = []
warnings = []
observed = {}
app = {}

class Bot:
    async def start(self):
        return None

    async def get_me(self):
        return SimpleNamespace(username="bot", first_name="Bot")

async def verify(report, **_kwargs):
    report.add(preflight.OK, "preflight ok")

async def web_server():
    return app

class Runner:
    def __init__(self, app, **kwargs):
        pass

    async def setup(self):
        return None

class Site:
    def __init__(self, runner, address, port):
        pass

    async def start(self):
        return None

async def noop(*args, **kwargs):
    return None

async def no_public_url(*args, **kwargs):
    observed.update(app[CONFIGURATION_STATUS_KEY])
    return []

class Prewarm:
    def __init__(self):
        self.shortener_task = asyncio.get_running_loop().create_future()
        self.shortener_task.set_result([
            (preflight.WARN, "⚠ URL_SHORTENER_SITE: check failed (the provider did not answer in time).")
        ])

    def cancel(self):
        pass

    async def aclose(self):
        return None

entry.CHECK_ONLY = False
entry.StreamBot = Bot()
entry.print_banner = lambda: None
entry.preflight.verify_configuration = verify
entry.preflight.check_public_url = no_public_url
entry.initialize_clients = noop
entry.start_secondary_clients = noop
entry.web_server = web_server
entry.web.AppRunner = Runner
entry.web.TCPSite = Site
entry.set_commands = noop
entry._handle_restart_message = noop
entry.import_plugins = noop
entry.request_executor = noop
entry.ping_server = noop
entry.watch_channel = noop
entry.idle = noop
entry.start_prewarm = lambda: Prewarm()
entry.schedule_index_ensure = lambda *_args: asyncio.create_task(asyncio.sleep(0))
entry.logger.info = lambda text, *args, **kwargs: report_logs.append(text)
entry.logger.warning = lambda text, *args, **kwargs: warnings.append(text)
entry.logger.error = lambda *args, **kwargs: None

async def main():
    await entry._start_services({"app_runner": None, "background_tasks": []})
    await asyncio.sleep(0)

entry.LOOP.run_until_complete(main())
assert observed["warnings"] == 1, observed
assert observed["ready"] is False, observed
assert observed["degraded"] is True, observed
logged_report = "\n".join(report_logs)
combined = logged_report + "\n" + "\n".join(warnings)
assert combined.count("URL_SHORTENER_SITE") == 1, (logged_report, warnings)
from Thunder.utils.logger import listener
listener.stop()
entry.LOOP.close()
print("CLEANUP_OK")
''')


def test_pending_shortener_result_updates_summary_during_post_bind_checks():
    run_probe(r'''
import asyncio
from types import SimpleNamespace
import Thunder.__main__ as entry
from Thunder.server.stream_routes import CONFIGURATION_STATUS_KEY
from Thunder.utils import preflight

observed = {}
app = {}
prewarm_holder = {}

class Bot:
    async def start(self):
        return None

    async def get_me(self):
        return SimpleNamespace(username="bot", first_name="Bot")

async def verify(report, **_kwargs):
    report.add(preflight.OK, "preflight ok")

async def web_server():
    return app

class Runner:
    def __init__(self, app, **kwargs):
        pass

    async def setup(self):
        return None

class Site:
    def __init__(self, runner, address, port):
        pass

    async def start(self):
        return None

async def noop(*args, **kwargs):
    return None

async def no_public_url(*args, **kwargs):
    summary = app[CONFIGURATION_STATUS_KEY]
    observed["before"] = dict(summary)
    prewarm_holder["prewarm"].shortener_task.set_result([
        (preflight.WARN, "⚠ URL_SHORTENER_SITE: check failed (the provider did not answer in time).")
    ])
    for _ in range(20):
        await asyncio.sleep(0)
        if summary["warnings"]:
            break
    observed["after"] = dict(summary)
    return []

class Prewarm:
    def __init__(self):
        self.shortener_task = asyncio.get_running_loop().create_future()

    def cancel(self):
        pass

    async def aclose(self):
        return None

def start_prewarm():
    prewarm = Prewarm()
    prewarm_holder["prewarm"] = prewarm
    return prewarm

entry.CHECK_ONLY = False
entry.StreamBot = Bot()
entry.print_banner = lambda: None
entry.preflight.verify_configuration = verify
entry.preflight.check_public_url = no_public_url
entry.initialize_clients = noop
entry.start_secondary_clients = noop
entry.web_server = web_server
entry.web.AppRunner = Runner
entry.web.TCPSite = Site
entry.set_commands = noop
entry._handle_restart_message = noop
entry.import_plugins = noop
entry.request_executor = noop
entry.ping_server = noop
entry.watch_channel = noop
entry.idle = noop
entry.start_prewarm = start_prewarm
entry.schedule_index_ensure = lambda *_args: asyncio.create_task(asyncio.sleep(0))
entry.logger.info = lambda *args, **kwargs: None
entry.logger.warning = lambda *args, **kwargs: None
entry.logger.error = lambda *args, **kwargs: None

async def main():
    await entry._start_services({"app_runner": None, "background_tasks": []})
    await asyncio.sleep(0)

entry.LOOP.run_until_complete(main())
assert observed["before"]["warnings"] == 0, observed
assert observed["before"]["ready"] is True, observed
assert observed["after"]["warnings"] == 1, observed
assert observed["after"]["ready"] is False, observed
assert observed["after"]["degraded"] is True, observed
from Thunder.utils.logger import listener
listener.stop()
entry.LOOP.close()
print("CLEANUP_OK")
''')


def test_startup_elapsed_uses_the_monotonic_clock():
    run_probe(r'''
import builtins
import Thunder.__main__ as entry

printed = []
real_print = builtins.print
builtins.print = lambda *args, **kwargs: printed.append(" ".join(str(arg) for arg in args))

class FakeTime:
    def __init__(self):
        self.values = iter([100.0, 112.5])

    def monotonic(self):
        return next(self.values)

entry.time = FakeTime()

class Bot:
    async def start(self):
        return None

    async def get_me(self):
        from types import SimpleNamespace
        return SimpleNamespace(username="bot", first_name="Bot")

async def verify(report, **_kwargs):
    return None

async def noop(*args, **kwargs):
    return None

async def no_public_url(*args, **kwargs):
    return []

async def web_server():
    return {}

class Runner:
    def __init__(self, app, **kwargs):
        pass

    async def setup(self):
        return None

class Site:
    def __init__(self, runner, address, port):
        pass

    async def start(self):
        return None

entry.CHECK_ONLY = False
entry.StreamBot = Bot()
entry.print_banner = lambda: None
entry.preflight.verify_configuration = verify
entry.preflight.check_public_url = no_public_url
entry.preflight.collect_shortener_prewarm = noop
entry.initialize_clients = noop
entry.start_secondary_clients = noop
entry.record_shortener_probe = noop
entry.web_server = web_server
entry.web.AppRunner = Runner
entry.web.TCPSite = Site
entry.set_commands = noop
entry._handle_restart_message = noop
entry.import_plugins = noop
entry.request_executor = noop
entry.ping_server = noop
entry.watch_channel = noop
entry.idle = noop
entry.start_prewarm = lambda: Prewarm()
entry.schedule_index_ensure = lambda *_args: None
entry.logger.info = lambda *args, **kwargs: None
entry.logger.error = lambda *args, **kwargs: None

entry.LOOP.run_until_complete(entry._start_services({"app_runner": None, "background_tasks": []}))
builtins.print = real_print
assert any("Startup Time: 12.50 seconds" in line for line in printed), printed
from Thunder.utils.logger import listener
listener.stop()
entry.LOOP.close()
print("CLEANUP_OK")
''')


def test_cleanup_is_shielded_until_teardown_finishes_before_cancellation_propagates():
    run_probe(r'''
import asyncio
import Thunder.__main__ as entry

calls = []
started = asyncio.Event()
release = asyncio.Event()

class Runner:
    async def cleanup(self):
        started.set()
        await release.wait()
        calls.append("runner")

async def cleanup_clients():
    calls.append("clients")

async def shutdown():
    calls.append("limiter")

async def close():
    calls.append("database")

entry.StreamBot = type("Client", (), {"is_initialized": False, "is_connected": False})()
entry.cleanup_clients = cleanup_clients
entry.rate_limiter.shutdown = shutdown
entry.db.close = close

async def main():
    task = asyncio.create_task(entry.cleanup_services({
        "app_runner": Runner(), "background_tasks": [],
    }))
    await started.wait()
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()
    assert "database" not in calls
    release.set()
    try:
        await task
    except asyncio.CancelledError:
        pass
    else:
        raise AssertionError("cleanup cancellation must propagate after safe teardown")
    assert calls == ["runner", "limiter", "clients", "database"], calls
    print("CLEANUP_OK")

entry.LOOP.run_until_complete(main())
from Thunder.utils.logger import listener
listener.stop()
entry.LOOP.close()
''')


def test_cancel_and_drain_survives_repeated_keyboard_interrupts():
    run_probe(r'''
import asyncio
import Thunder.__main__ as entry

calls = []
real_loop = entry.LOOP

async def worker():
    try:
        await asyncio.Event().wait()
    finally:
        calls.append("cleanup")

async def setup():
    task = asyncio.create_task(worker())
    await asyncio.sleep(0)
    return task

task = real_loop.run_until_complete(setup())

class InterruptingLoop:
    def __init__(self):
        self.calls = 0

    def run_until_complete(self, future):
        self.calls += 1
        if self.calls == 1:
            raise KeyboardInterrupt
        return real_loop.run_until_complete(future)

proxy = InterruptingLoop()
entry.LOOP = proxy
entry._cancel_and_drain(task)
assert proxy.calls >= 2
assert task.done() and task.cancelled()
assert calls == ["cleanup"]
entry.LOOP = real_loop
from Thunder.utils.logger import listener
listener.stop()
real_loop.close()
print("CLEANUP_OK")
''')


def test_cancellation_during_preflight_runs_the_same_cleanup():
    run_probe(r'''
import asyncio
from types import SimpleNamespace
import Thunder.__main__ as entry

calls = []

class Client:
    is_initialized = True

    async def start(self):
        calls.append("start")

    async def get_me(self):
        return SimpleNamespace(username="thunder_bot", first_name="Thunder")

    async def stop(self):
        calls.append("primary")
        self.is_initialized = False

async def cleanup_clients():
    calls.append("clients")

async def verify(report, **_kwargs):
    raise asyncio.CancelledError

async def shutdown():
    calls.append("limiter")

async def close():
    calls.append("database")

entry.CHECK_ONLY = False
entry.StreamBot = Client()
entry.preflight.verify_configuration = verify
entry.cleanup_clients = cleanup_clients
entry.rate_limiter.shutdown = shutdown
entry.db.close = close


entry.start_prewarm = lambda: Prewarm()

async def main():
    task = asyncio.create_task(entry.start_services())
    try:
        await task
    except asyncio.CancelledError:
        pass
    else:
        raise AssertionError("cancellation should propagate")
    assert calls == ["start", "limiter", "clients", "primary", "database"], calls
    print("CLEANUP_OK")

entry.LOOP.run_until_complete(main())
from Thunder.utils.logger import listener
listener.stop()
entry.LOOP.close()
''')


def test_owner_alerts_always_use_the_primary_bot():
    run_probe(r'''
from pyrogram.errors import FloodPremiumWait, FloodWait
import Thunder.__main__ as entry

calls = []
sleeps = []

class Primary:
    async def send_message(self, chat_id, text):
        calls.append(("primary", chat_id, text))
        if len(calls) == 1:
            raise FloodWait(value=3)
        if len(calls) == 2:
            raise FloodPremiumWait(value=4)

class Secondary:
    async def send_message(self, chat_id, text):
        raise RuntimeError("secondary cannot initiate this chat")

async def no_sleep(seconds):
    sleeps.append(seconds)

entry.StreamBot = Primary()
entry.Var.OWNER_ID = 123
entry.asyncio.sleep = no_sleep
from Thunder.bot import multi_clients, work_loads
multi_clients.clear()
multi_clients.update({0: entry.StreamBot, 1: Secondary()})
work_loads.clear()
work_loads.update({0: 1, 1: 0})
entry.LOOP.run_until_complete(entry.notify_owner("alert"))
assert calls == [("primary", 123, "alert")] * 3, calls
assert sleeps == [3, 4]
from Thunder.utils.logger import listener
listener.stop()
entry.LOOP.close()
print("CLEANUP_OK")
''')


def test_check_mode_retries_floodwait_like_normal_startup():
    run_probe(r'''
import asyncio
from types import SimpleNamespace
from pyrogram.errors import FloodWait
import Thunder.__main__ as entry

calls = {"start": 0}
sleeps = []

class Bot:
    async def start(self):
        calls["start"] += 1
        if calls["start"] == 1:
            raise FloodWait(value=3)

    async def get_me(self):
        return SimpleNamespace(username="bot")

async def verify(report, **_kwargs):
    return None

async def initialize(report):
    return None

async def no_sleep(seconds):
    sleeps.append(seconds)

entry.StreamBot = Bot()
entry.preflight.verify_configuration = verify
entry.initialize_clients = initialize
entry.asyncio.sleep = no_sleep


entry.start_prewarm = lambda: Prewarm()
try:
    entry.LOOP.run_until_complete(entry.check_configuration_only())
except SystemExit as exc:
    assert exc.code == 0
else:
    raise AssertionError("check mode should exit")
assert calls["start"] == 2
assert sleeps == [3]
from Thunder.utils.logger import listener
listener.stop()
entry.LOOP.close()
print("CLEANUP_OK")
''')


def test_check_mode_reports_secondary_failures_without_primary_advice():
    run_probe(r'''
from types import SimpleNamespace
import Thunder.__main__ as entry

logs = []

class Bot:
    async def start(self):
        return None

    async def get_me(self):
        return SimpleNamespace(username="bot")

async def verify(report, **_kwargs):
    return None

async def fail_secondaries(report):
    raise RuntimeError("secondary remained connected")

entry.StreamBot = Bot()
entry.preflight.verify_configuration = verify
entry.initialize_clients = fail_secondaries
entry.logger.info = lambda text: logs.append(text)
entry.logger.error = lambda *args, **kwargs: None


entry.start_prewarm = lambda: Prewarm()
try:
    entry.LOOP.run_until_complete(entry.check_configuration_only())
except SystemExit as exc:
    assert exc.code == 1
else:
    raise AssertionError("check mode should fail")
text = "\n".join(logs)
assert "Secondary client initialization" in text
assert "Check BOT_TOKEN" not in text
from Thunder.utils.logger import listener
listener.stop()
entry.LOOP.close()
print("CLEANUP_OK")
''')


def test_check_mode_reports_secondary_fatal_base_exception():
    run_probe(r'''
from types import SimpleNamespace
import Thunder.__main__ as entry

logs = []

class Bot:
    async def start(self):
        return None

    async def get_me(self):
        return SimpleNamespace(username="bot")

async def verify(report, **_kwargs):
    return None

async def fatal_secondaries(report):
    raise SystemExit(0)

entry.StreamBot = Bot()
entry.preflight.verify_configuration = verify
entry.initialize_clients = fatal_secondaries
entry.logger.info = lambda text: logs.append(text)
entry.logger.error = lambda *args, **kwargs: None
entry.start_prewarm = lambda: Prewarm()
try:
    entry.LOOP.run_until_complete(entry.check_configuration_only())
except SystemExit as exc:
    assert exc.code == 1, exc.code
else:
    raise AssertionError("check mode should fail")
text = "\n".join(logs)
assert "Secondary client initialization" in text
from Thunder.utils.logger import listener
listener.stop()
entry.LOOP.close()
print("CLEANUP_OK")
''')


def test_check_mode_classifies_primary_token_and_api_rejections():
    run_probe(r'''
from pyrogram.errors import AccessTokenExpired, AccessTokenInvalid, ApiIdInvalid, Unauthorized
import Thunder.__main__ as entry

entry.logger.error = lambda *args, **kwargs: None


entry.start_prewarm = lambda: Prewarm()

for error_cls, expected in (
    (AccessTokenInvalid, ("rejected this token", "BOT_TOKEN")),
    (AccessTokenExpired, ("rejected this token", "BOT_TOKEN")),
    (Unauthorized, ("rejected this token", "BOT_TOKEN")),
    (ApiIdInvalid, ("API_ID/API_HASH",)),
):
    logs = []

    class Bot:
        async def start(self):
            raise error_cls()

    entry.StreamBot = Bot()
    entry.logger.info = lambda text, _logs=logs: _logs.append(text)
    try:
        entry.LOOP.run_until_complete(entry.check_configuration_only())
    except SystemExit as exc:
        assert exc.code == 1
    else:
        raise AssertionError("check mode should fail")
    text = "\n".join(logs)
    for needle in expected:
        assert needle in text, (error_cls.__name__, text)

from Thunder.utils.logger import listener
listener.stop()
entry.LOOP.close()
print("CLEANUP_OK")
''')


def test_primary_connect_reuses_the_me_from_start():
    run_probe(r'''
import asyncio
from types import SimpleNamespace
import Thunder.__main__ as entry
from Thunder.utils import preflight

class Bot:
    def __init__(self):
        self.me = None
        self.get_me_calls = 0

    async def start(self):
        self.me = await self.get_me()

    async def get_me(self):
        self.get_me_calls += 1
        return SimpleNamespace(username="thunder_bot", first_name="Thunder")

entry.StreamBot = Bot()

async def main():
    bot_info = await entry._connect_primary()
    assert bot_info.username == "thunder_bot"
    results = await preflight.check_bot_token(entry.StreamBot, reuse_me=True)
    assert results[0][0] == preflight.OK
    assert entry.StreamBot.get_me_calls == 1

entry.LOOP.run_until_complete(main())
from Thunder.utils.logger import listener
listener.stop()
entry.LOOP.close()
print("CLEANUP_OK")
''')


def test_normal_startup_classifies_primary_token_and_api_rejections():
    run_probe(r'''
from pyrogram.errors import AccessTokenExpired, AccessTokenInvalid, ApiIdInvalid, Unauthorized
import Thunder.__main__ as entry

calls = []

async def verify(report, **_kwargs):
    calls.append("verify")

async def initialize(report):
    calls.append("secondaries")

entry.CHECK_ONLY = False
entry.print_banner = lambda: None
entry.preflight.verify_configuration = verify
entry.initialize_clients = initialize
entry.logger.error = lambda *args, **kwargs: None


entry.start_prewarm = lambda: Prewarm()

for fail_in_get_me in (False, True):
    for error_cls, expected in (
        (AccessTokenInvalid, ("rejected this token", "BOT_TOKEN")),
        (AccessTokenExpired, ("rejected this token", "BOT_TOKEN")),
        (Unauthorized, ("rejected this token", "BOT_TOKEN")),
        (ApiIdInvalid, ("API_ID/API_HASH",)),
    ):
        logs = []

        class Bot:
            async def start(self):
                if not fail_in_get_me:
                    raise error_cls()

            async def get_me(self):
                raise error_cls()

        entry.StreamBot = Bot()
        entry.logger.info = lambda *args, _logs=logs, **kwargs: _logs.append(" ".join(str(a) for a in args))
        try:
            resources = dict(app_runner=None, background_tasks=[])
            entry.LOOP.run_until_complete(entry._start_services(resources))
        except SystemExit as exc:
            assert exc.code == 1
        else:
            raise AssertionError("startup should fail")
        assert calls == [], calls
        text = "\n".join(logs)
        for needle in expected:
            assert needle in text, (fail_in_get_me, error_cls.__name__, text)

from Thunder.utils.logger import listener
listener.stop()
entry.LOOP.close()
print("CLEANUP_OK")
''')


def test_normal_startup_stops_before_secondaries_after_preflight_failure():
    run_probe(r'''
from types import SimpleNamespace
import Thunder.__main__ as entry

calls = []

class Bot:
    async def start(self):
        return None

    async def get_me(self):
        return SimpleNamespace(username="bot", first_name="Bot")

async def verify(report, **_kwargs):
    report.add("fail", "database cannot write")

async def initialize(report):
    calls.append("secondaries")

entry.CHECK_ONLY = False
entry.StreamBot = Bot()
entry.print_banner = lambda: None
entry.preflight.verify_configuration = verify
entry.initialize_clients = initialize
entry.logger.info = lambda *args, **kwargs: None
entry.logger.error = lambda *args, **kwargs: None


entry.start_prewarm = lambda: Prewarm()
try:
    entry.LOOP.run_until_complete(entry._start_services({"app_runner": None, "background_tasks": []}))
except SystemExit as exc:
    assert exc.code == 1
else:
    raise AssertionError("startup should fail")
assert calls == [], calls
from Thunder.utils.logger import listener
listener.stop()
entry.LOOP.close()
print("CLEANUP_OK")
''')


def test_cleanup_lets_the_request_executor_drain_before_cancelling_it():
    run_probe(r'''
import asyncio
import Thunder.__main__ as entry

calls = []
shutdown_started = asyncio.Event()
release = asyncio.Event()

async def shutdown():
    calls.append("limiter")
    shutdown_started.set()

async def cleanup_clients():
    calls.append("clients")

async def close():
    calls.append("database")

async def executor():
    try:
        await release.wait()
        calls.append("executor")
    except asyncio.CancelledError:
        calls.append("cancelled")
        raise

entry.StreamBot = type("Client", (), {"is_initialized": False, "is_connected": False})()
entry.rate_limiter.shutdown = shutdown
entry.cleanup_clients = cleanup_clients
entry.db.close = close

async def main():
    task = asyncio.create_task(executor(), name="request_executor_task")
    cleanup = asyncio.create_task(entry.cleanup_services({
        "app_runner": None, "background_tasks": [task],
    }))
    await shutdown_started.wait()
    await asyncio.sleep(0)
    assert not task.cancelled()
    assert "executor" not in calls
    release.set()
    await cleanup
    assert calls == ["limiter", "executor", "clients", "database"], calls
    print("CLEANUP_OK")

entry.LOOP.run_until_complete(main())
from Thunder.utils.logger import listener
listener.stop()
entry.LOOP.close()
''')


def test_cleanup_finishes_before_propagating_a_repeated_keyboard_interrupt():
    run_probe(r'''
import Thunder.__main__ as entry

calls = []

async def shutdown():
    calls.append("limiter")

async def cleanup_clients():
    calls.append("clients")

async def close():
    calls.append("database")

entry.StreamBot = type("Client", (), {"is_initialized": False, "is_connected": False})()
entry.rate_limiter.shutdown = shutdown
entry.cleanup_clients = cleanup_clients
entry.db.close = close
real_shield = entry.asyncio.shield
state = {"calls": 0}

def interrupt_once(task):
    state["calls"] += 1
    if state["calls"] == 1:
        raise KeyboardInterrupt
    return real_shield(task)

entry.asyncio.shield = interrupt_once
try:
    entry.LOOP.run_until_complete(entry.cleanup_services({
        "app_runner": None, "background_tasks": [],
    }))
except KeyboardInterrupt:
    pass
else:
    raise AssertionError("the repeated interrupt should propagate after cleanup")
assert calls == ["limiter", "clients", "database"], calls
from Thunder.utils.logger import listener
listener.stop()
entry.LOOP.close()
print("CLEANUP_OK")
''')


def test_keyboard_interrupt_during_executor_drain_finishes_cleanup():
    run_probe(r'''
import asyncio
import Thunder.__main__ as entry

calls = []

async def shutdown():
    calls.append("limiter")

async def cleanup_clients():
    calls.append("clients")

async def close():
    calls.append("database")

async def executor():
    await asyncio.Event().wait()

entry.StreamBot = type("Client", (), {"is_initialized": False, "is_connected": False})()
entry.rate_limiter.shutdown = shutdown
entry.cleanup_clients = cleanup_clients
entry.db.close = close
real_wait = entry.asyncio.wait
state = {"calls": 0}

def interrupt_once(tasks, *args, **kwargs):
    state["calls"] += 1
    if state["calls"] == 1:
        raise KeyboardInterrupt
    return real_wait(tasks, *args, **kwargs)

entry.asyncio.wait = interrupt_once

async def main():
    task = asyncio.create_task(executor(), name="request_executor_task")
    await entry.cleanup_services({
        "app_runner": None, "background_tasks": [task],
    })

try:
    entry.LOOP.run_until_complete(main())
except KeyboardInterrupt:
    pass
else:
    raise AssertionError("the interrupt should propagate after cleanup")
assert calls == ["limiter", "clients", "database"], calls
from Thunder.utils.logger import listener
listener.stop()
entry.LOOP.close()
print("CLEANUP_OK")
''')


def test_request_executor_cancellation_has_a_hard_cleanup_bound():
    run_probe(r'''
import asyncio
import Thunder.__main__ as entry

calls = []
release = asyncio.Event()

async def shutdown():
    calls.append("limiter")

async def cleanup_clients():
    calls.append("clients")

async def close():
    calls.append("database")

async def executor():
    try:
        await asyncio.Event().wait()
    except asyncio.CancelledError:
        calls.append("cancelled")
        await release.wait()
        calls.append("released")

entry.REQUEST_DRAIN_SECONDS = 0.01
entry.REQUEST_CANCEL_SECONDS = 0.01
entry.StreamBot = type("Client", (), {"is_initialized": False, "is_connected": False})()
entry.rate_limiter.shutdown = shutdown
entry.cleanup_clients = cleanup_clients
entry.db.close = close

async def main():
    task = asyncio.create_task(executor(), name="request_executor_task")
    cleanup = asyncio.create_task(entry.cleanup_services({
        "app_runner": None, "background_tasks": [task],
    }))
    done, _pending = await asyncio.wait({cleanup}, timeout=1)
    if cleanup not in done:
        release.set()
        await cleanup
        raise AssertionError("cleanup blocked on a cancellation-suppressing task")
    await cleanup
    assert "database" in calls
    assert not task.done()
    release.set()
    await task
    print("CLEANUP_OK")

entry.LOOP.run_until_complete(main())
from Thunder.utils.logger import listener
listener.stop()
entry.LOOP.close()
''')


def test_primary_stop_does_not_retry_after_timeout_cancellation():
    run_probe(r'''
import asyncio
import Thunder.__main__ as entry

calls = []

class Client:
    is_initialized = True

    async def stop(self):
        calls.append("stop")
        await asyncio.sleep(30)

async def noop():
    return None

async def close():
    calls.append("database")

entry.CLEANUP_BUDGET_SECONDS = 4.1
entry.DB_CLOSE_RESERVE_SECONDS = 2.0
entry.SHORTENER_CLOSE_SECONDS = 2.0
entry.StreamBot = Client()
entry.rate_limiter.shutdown = noop
entry.cleanup_clients = noop
entry.db.close = close

entry.LOOP.run_until_complete(entry.cleanup_services({"app_runner": None, "background_tasks": []}))
assert calls == ["stop", "database"], calls
from Thunder.utils.logger import listener
listener.stop()
entry.LOOP.close()
print("CLEANUP_OK")
''')


def test_the_port_is_bound_before_secondary_clients_start():
    run_probe(r'''
import asyncio
from types import SimpleNamespace
import Thunder.__main__ as entry

bound = asyncio.Event()
events = []

class Bot:
    async def start(self):
        return None

    async def get_me(self):
        return SimpleNamespace(username="bot", first_name="Bot")

async def verify(report, **_kwargs):
    return None

async def initialize(report):
    events.append(bound.is_set())

async def web_server():
    return {}

class Runner:
    def __init__(self, app, **kwargs):
        pass

    async def setup(self):
        return None

class Site:
    def __init__(self, runner, address, port):
        pass

    async def start(self):
        assert entry.multi_clients.get(0) is entry.StreamBot
        assert entry.work_loads.get(0) == 0
        bound.set()

async def stop_after_bind():
    raise RuntimeError("stop once the port is bound")

async def noop(*args, **kwargs):
    return None

async def no_public_url(*args, **kwargs):
    return []

entry.StreamBot = Bot()
entry.print_banner = lambda: None
entry.preflight.verify_configuration = verify
entry.preflight.check_public_url = no_public_url
entry.initialize_clients = initialize
entry.web_server = web_server
entry.web.AppRunner = Runner
entry.web.TCPSite = Site
entry.set_commands = stop_after_bind
entry._handle_restart_message = noop
entry.record_shortener_probe = noop
entry.logger.info = lambda *args, **kwargs: None
entry.logger.error = lambda *args, **kwargs: None


entry.start_prewarm = lambda: Prewarm()

async def main():
    try:
        await entry._start_services({"app_runner": None, "background_tasks": []})
    except SystemExit as exc:
        assert exc.code == 1
    else:
        raise AssertionError("the stub must stop startup after the bind")
    await asyncio.sleep(0)

entry.LOOP.run_until_complete(main())
assert events == [True], events
from Thunder.utils.logger import listener
listener.stop()
entry.LOOP.close()
print("CLEANUP_OK")
''')


def test_a_failing_post_bind_child_cancels_its_siblings():
    run_probe(r'''
import asyncio
from types import SimpleNamespace
import Thunder.__main__ as entry

url_started = asyncio.Event()
sibling_cancelled = asyncio.Event()

class Bot:
    async def start(self):
        return None

    async def get_me(self):
        return SimpleNamespace(username="bot", first_name="Bot")

async def verify(report, **_kwargs):
    return None

async def initialize(report):
    return None

async def web_server():
    return {}

class Runner:
    def __init__(self, app, **kwargs):
        pass

    async def setup(self):
        return None

class Site:
    def __init__(self, runner, address, port):
        pass

    async def start(self):
        return None

async def failing_commands():
    await url_started.wait()
    raise RuntimeError("commands failed")

async def blocking_public_url(*args, **kwargs):
    url_started.set()
    try:
        await asyncio.Event().wait()
    finally:
        sibling_cancelled.set()

async def noop(*args, **kwargs):
    return None


entry.CHECK_ONLY = False
entry.StreamBot = Bot()
entry.print_banner = lambda: None
entry.preflight.verify_configuration = verify
entry.preflight.check_public_url = blocking_public_url
entry.initialize_clients = initialize
entry.start_secondary_clients = noop
entry.web_server = web_server
entry.web.AppRunner = Runner
entry.web.TCPSite = Site
entry.set_commands = failing_commands
entry._handle_restart_message = noop
entry.record_shortener_probe = noop
entry.start_prewarm = lambda: Prewarm()
entry.logger.info = lambda *args, **kwargs: None
entry.logger.error = lambda *args, **kwargs: None

async def main():
    try:
        await entry._start_services({"app_runner": None, "background_tasks": []})
    except SystemExit as exc:
        assert exc.code == 1
    else:
        raise AssertionError("startup should fail")
    await asyncio.sleep(0)
    assert sibling_cancelled.is_set(), "sibling must be cancelled"
    assert not any(
        task.get_name() == "public_url_check_task" and not task.done()
        for task in asyncio.all_tasks()
    )

entry.LOOP.run_until_complete(main())
from Thunder.utils.logger import listener
listener.stop()
entry.LOOP.close()
print("CLEANUP_OK")
''')


def test_post_bind_work_refreshes_the_configuration_summary():
    run_probe(r'''
import asyncio
from types import SimpleNamespace
import Thunder.__main__ as entry
from Thunder.utils import preflight

captured = {}

class Bot:
    async def start(self):
        return None

    async def get_me(self):
        return SimpleNamespace(username="bot", first_name="Bot")

async def verify(report, **_kwargs):
    report.add(preflight.OK, "preflight ok")

async def initialize(report):
    return None

class App(dict):
    def __setitem__(self, key, value):
        captured["summary"] = value
        super().__setitem__(key, value)

async def web_server():
    return App()

class Runner:
    def __init__(self, app, **kwargs):
        pass

    async def setup(self):
        return None

class Site:
    def __init__(self, runner, address, port):
        pass

    async def start(self):
        return None

async def noop(*args, **kwargs):
    return None

async def warning_public_url(*args, **kwargs):
    return [(preflight.WARN, "⚠ public URL warning")]


entry.CHECK_ONLY = False
entry.StreamBot = Bot()
entry.print_banner = lambda: None
entry.preflight.verify_configuration = verify
entry.preflight.check_public_url = warning_public_url
entry.initialize_clients = initialize
entry.start_secondary_clients = noop
entry.web_server = web_server
entry.web.AppRunner = Runner
entry.web.TCPSite = Site
entry.set_commands = noop
entry._handle_restart_message = noop
entry.record_shortener_probe = noop
entry.import_plugins = noop
entry.request_executor = noop
entry.ping_server = noop
entry.watch_channel = noop
entry.idle = noop
entry.start_prewarm = lambda: Prewarm()
entry.schedule_index_ensure = lambda *_args: asyncio.create_task(asyncio.sleep(0))
entry.logger.info = lambda *args, **kwargs: None
entry.logger.error = lambda *args, **kwargs: None

async def main():
    await entry._start_services({"app_runner": None, "background_tasks": []})
    await asyncio.sleep(0)
    summary = captured["summary"]
    assert summary["warnings"] == 1, summary
    assert summary["passed"] == 1, summary
    assert summary["failures"] == 0, summary
    assert summary["ready"] is False, summary
    assert summary["degraded"] is True, summary

entry.LOOP.run_until_complete(main())
from Thunder.utils.logger import listener
listener.stop()
entry.LOOP.close()
print("CLEANUP_OK")
''')


def test_a_failing_secondary_is_reported_without_claiming_the_bot_did_not_start():
    run_probe(r'''
import Thunder.__main__ as entry
from Thunder.utils import preflight

logs = []

async def initialize(report):
    report.add("fail", "✖ MULTI_TOKEN12: Telegram rejected this token.")

entry.initialize_clients = initialize
entry.logger.info = lambda text: logs.append(text)

base_report = preflight.Report()
base_report.add(preflight.OK, "BOT_TOKEN verified")
summary = {
    "ready": True,
    "degraded": False,
    "passed": 1,
    "warnings": 0,
    "failures": 0,
    "indexes_ok": None,
}
entry.LOOP.run_until_complete(entry.start_secondary_clients(base_report, summary))
text = "\n".join(logs)
assert "MULTI_TOKEN12" in text, text
assert "BOT_TOKEN verified" not in text, text
assert "did not start" not in text, text
assert "Fix them, then restart to apply" in text, text
assert summary["ready"] is False, summary
assert summary["degraded"] is True, summary
from Thunder.utils.logger import listener
listener.stop()
entry.LOOP.close()
print("CLEANUP_OK")
''')


def test_secondary_fatal_base_exception_is_reported_without_crashing_background_task():
    run_probe(r'''
import Thunder.__main__ as entry
from Thunder.utils import preflight

logs = []

async def fatal_secondaries(report):
    raise SystemExit(0)

entry.initialize_clients = fatal_secondaries
entry.logger.info = lambda text: logs.append(text)
entry.logger.error = lambda *args, **kwargs: None

base_report = preflight.Report()
base_report.add(preflight.OK, "BOT_TOKEN verified")
summary = {
    "ready": True,
    "degraded": False,
    "passed": 1,
    "warnings": 0,
    "failures": 0,
    "indexes_ok": None,
}
entry.LOOP.run_until_complete(entry.start_secondary_clients(base_report, summary))
text = "\n".join(logs)
assert "Secondary client initialization could not finish" in text, text
assert summary["failures"] == 1, summary
assert summary["ready"] is False, summary
assert summary["degraded"] is True, summary
from Thunder.utils.logger import listener
listener.stop()
entry.LOOP.close()
print("CLEANUP_OK")
''')


def test_secondary_keyboard_interrupt_propagates():
    run_probe(r'''
import Thunder.__main__ as entry
from Thunder.utils import preflight

async def interrupted_secondaries(report):
    raise KeyboardInterrupt

entry.initialize_clients = interrupted_secondaries
base_report = preflight.Report()
base_report.add(preflight.OK, "BOT_TOKEN verified")
summary = {
    "ready": True,
    "degraded": False,
    "passed": 1,
    "warnings": 0,
    "failures": 0,
    "indexes_ok": None,
}
task = entry.LOOP.create_task(entry.start_secondary_clients(base_report, summary))
try:
    entry.LOOP.run_until_complete(task)
except KeyboardInterrupt:
    print("KI_PROPAGATED")
else:
    raise AssertionError("KeyboardInterrupt should propagate")
assert task.done()
assert isinstance(task.exception(), KeyboardInterrupt)
assert summary["failures"] == 0, summary
from Thunder.utils.logger import listener
listener.stop()
entry.LOOP.close()
print("CLEANUP_OK")
''')


def test_secondary_fatal_base_exception_closes_abandoned_clients():
    run_probe(r'''
import Thunder.__main__ as entry
from Thunder.bot import cleanup_registry, multi_clients
from Thunder.utils import preflight

closed = []

class Storage:
    def __init__(self, name):
        self.name = name
        self.conn = object()

    def close(self):
        closed.append(f"storage:{self.name}")
        self.conn = None

class Client:
    is_initialized = True
    is_connected = True

    def __init__(self, name):
        self.name = name
        self.storage = Storage(name)

    async def stop(self, block=True):
        closed.append(f"stop:{self.name}")
        self.is_initialized = False
        self.is_connected = False

async def fatal_secondaries(report):
    raise SystemExit(0)

healthy = Client("healthy")
failed = Client("failed")
multi_clients[0] = healthy
cleanup_registry[1] = failed
entry.initialize_clients = fatal_secondaries
entry.logger.info = lambda text: None
entry.logger.error = lambda *args, **kwargs: None

base_report = preflight.Report()
base_report.add(preflight.OK, "BOT_TOKEN verified")
summary = {
    "ready": True,
    "degraded": False,
    "passed": 1,
    "warnings": 0,
    "failures": 0,
    "indexes_ok": None,
}
entry.LOOP.run_until_complete(entry.start_secondary_clients(base_report, summary))
assert closed == ["stop:failed", "storage:failed"], closed
assert 1 not in cleanup_registry
assert multi_clients[0] is healthy
assert summary["failures"] == 1, summary
from Thunder.utils.logger import listener
listener.stop()
entry.LOOP.close()
print("CLEANUP_OK")
''')


def test_empty_secondary_startup_does_not_log_duplicate_report():
    run_probe(r'''
import Thunder.__main__ as entry
from Thunder.utils import preflight

logs = []

async def initialize(report):
    return None

entry.initialize_clients = initialize
entry.logger.info = lambda text: logs.append(text)

base_report = preflight.Report()
summary = {"ready": True, "degraded": False, "passed": 0, "warnings": 0, "failures": 0, "indexes_ok": None}
entry.LOOP.run_until_complete(entry.start_secondary_clients(base_report, summary))
assert logs == [], logs
from Thunder.utils.logger import listener
listener.stop()
entry.LOOP.close()
print("CLEANUP_OK")
''')


def test_cleanup_closes_unconnected_primary_storage():
    run_probe(r'''
import Thunder.__main__ as entry

calls = []

class Storage:
    conn = object()

    async def close(self):
        calls.append("primary_storage")
        self.conn = None

class Client:
    is_initialized = False
    is_connected = False
    storage = Storage()

async def cleanup_clients():
    calls.append("clients")

async def shutdown():
    calls.append("limiter")

async def close_db():
    calls.append("database")

entry.rate_limiter.shutdown = shutdown
entry.cleanup_clients = cleanup_clients
entry.db.close = close_db
entry.StreamBot = Client()

async def main():
    await entry.cleanup_services({"app_runner": None, "background_tasks": []})
    assert calls == ["limiter", "clients", "primary_storage", "database"], calls
    assert entry.StreamBot.storage.conn is None
    print("CLEANUP_OK")

entry.LOOP.run_until_complete(main())
from Thunder.utils.logger import listener
listener.stop()
entry.LOOP.close()
''')


def test_heroku_cleanup_caps_fit_inside_work_budget():
    env = os.environ.copy()
    env["DYNO"] = "web.1"
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import Thunder.__main__ as entry; "
                "work = entry.CLEANUP_BUDGET_SECONDS - entry.DB_CLOSE_RESERVE_SECONDS "
                "- entry.SHORTENER_CLOSE_SECONDS; "
                "total = (entry.WEB_SHUTDOWN_TIMEOUT * 2) + entry.REQUEST_DRAIN_SECONDS "
                "+ (entry.REQUEST_CANCEL_SECONDS * 3); "
                "assert entry.REQUEST_CANCEL_SECONDS <= 2; "
                "assert total <= work, (total, work); "
                "print('CLEANUP_OK')"
            ),
        ],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "CLEANUP_OK" in result.stdout


def test_cleanup_consumes_shortener_task_exception_and_skips_wait_when_exhausted():
    run_probe(r'''
import asyncio
import Thunder.__main__ as entry

wait_calls = []
exception_reads = []
real_wait = entry.asyncio.wait

class DoneErrorTask:
    def __init__(self, name):
        self.name = name

    def done(self):
        return True

    def cancelled(self):
        return False

    def exception(self):
        exception_reads.append(self.name)
        return RuntimeError(f"{self.name} boom")

async def noop():
    return None

def spy_wait(tasks, *args, **kwargs):
    wait_calls.append(kwargs.get("timeout"))
    return real_wait(tasks, *args, **kwargs)

entry.CLEANUP_BUDGET_SECONDS = 0
entry.DB_CLOSE_RESERVE_SECONDS = 0
entry.SHORTENER_CLOSE_SECONDS = 0
entry.StreamBot = type("Client", (), {"is_initialized": False, "is_connected": False})()
entry.rate_limiter.shutdown = noop
entry.cleanup_clients = noop
entry.db.close = noop
entry.begin_close_shortener = lambda: None
entry.cancel_shortener_close = lambda: DoneErrorTask("close_task")
entry.asyncio.wait = spy_wait

class ShortenerFatal(BaseException):
    pass

async def failing_shortener():
    raise ShortenerFatal(7)

entry._close_shortener_cleanup = failing_shortener

async def main():
    await entry.cleanup_services({"app_runner": None, "background_tasks": []})
    assert wait_calls == [], wait_calls
    assert "close_task" in exception_reads, exception_reads

    exception_reads.clear()
    wait_calls.clear()
    entry.CLEANUP_BUDGET_SECONDS = 2
    entry.SHORTENER_CLOSE_SECONDS = 0.5
    entry.DB_CLOSE_RESERVE_SECONDS = 0.5
    await entry.cleanup_services({"app_runner": None, "background_tasks": []})
    assert "close_task" in exception_reads, exception_reads
    print("CLEANUP_OK")

entry.LOOP.run_until_complete(main())
from Thunder.utils.logger import listener
listener.stop()
entry.LOOP.close()
''')


def test_start_secondary_clients_abort_does_not_mutate_report_or_summary():
    run_probe(r'''
import asyncio
import Thunder.__main__ as entry
from Thunder.utils import preflight

logs = []

for exc_cls in (asyncio.CancelledError, KeyboardInterrupt):
    async def abort_secondaries(report, _exc=exc_cls):
        report.add(preflight.FAIL, "partial failure")
        raise _exc()

    entry.initialize_clients = abort_secondaries
    entry.logger.info = lambda text: logs.append(text)
    base_report = preflight.Report()
    base_report.add(preflight.OK, "BOT_TOKEN verified")
    summary = {
        "ready": True,
        "degraded": False,
        "passed": 1,
        "warnings": 0,
        "failures": 0,
        "indexes_ok": None,
    }
    try:
        entry.LOOP.run_until_complete(entry.start_secondary_clients(base_report, summary))
    except exc_cls:
        pass
    else:
        raise AssertionError(f"{exc_cls.__name__} should propagate")
    assert len(base_report.results) == 1, base_report.results
    assert summary["failures"] == 0, summary
    assert logs == [], logs

from Thunder.utils.logger import listener
listener.stop()
entry.LOOP.close()
print("CLEANUP_OK")
''')


def test_cleanup_defers_other_task_fatal_error_until_after_database_close():
    run_probe(r'''
import asyncio
import Thunder.__main__ as entry

calls = []

class WorkerFatal(BaseException):
    pass

async def exiting_worker():
    try:
        await asyncio.Event().wait()
    except asyncio.CancelledError:
        calls.append("worker_exit")
        raise WorkerFatal(2)

async def shutdown():
    calls.append("limiter")

async def cleanup_clients():
    calls.append("clients")

async def close():
    calls.append("database")

entry.StreamBot = type("Client", (), {"is_initialized": False, "is_connected": False})()
entry.rate_limiter.shutdown = shutdown
entry.cleanup_clients = cleanup_clients
entry.db.close = close
entry.logger.error = lambda *args, **kwargs: None

async def main():
    task = asyncio.create_task(exiting_worker(), name="exiting_task")
    await asyncio.sleep(0)
    try:
        await entry.cleanup_services({"app_runner": None, "background_tasks": [task]})
    except WorkerFatal as exc:
        assert exc.args == (2,), exc.args
    else:
        raise AssertionError("WorkerFatal should be re-raised after teardown")
    assert calls == ["limiter", "worker_exit", "clients", "database"], calls
    print("CLEANUP_OK")

entry.LOOP.run_until_complete(main())
from Thunder.utils.logger import listener
listener.stop()
entry.LOOP.close()
''')


def test_handlers_are_registered_before_the_client_connects():
    '''Regression: messages received during startup were dropped because no handler existed yet.'''
    run_probe(r'''
import asyncio
import Thunder.__main__ as entry
from Thunder.bot import StreamBot

seen = []

async def connect():
    seen.append(sum(len(group) for group in StreamBot.dispatcher.groups.values()))
    raise RuntimeError("stop here")

async def main():
    before = sum(len(group) for group in StreamBot.dispatcher.groups.values())
    entry.CHECK_ONLY = False
    entry.start_prewarm = lambda: None
    entry._connect_primary = connect
    try:
        await entry._start_services({"app_runner": None, "background_tasks": []})
    except SystemExit:
        pass
    assert seen[0] > before + 20, (before, seen)

entry.LOOP.run_until_complete(main())
from Thunder.utils.logger import listener
listener.stop()
entry.LOOP.close()
print("CLEANUP_OK")
''')


def test_a_broken_plugin_degrades_readiness(tmp_path):
    '''Regression: the bot reported ready while that plugin's commands were missing.'''
    (tmp_path / "broken.py").write_text("raise RuntimeError('bad plugin')", encoding="utf-8")
    run_probe(rf'''
import Thunder.__main__ as entry
from Thunder.server.stream_routes import configuration_summary
from Thunder.utils import preflight

entry.PLUGIN_PATH = {str(tmp_path / "*.py")!r}
report = preflight.Report()
assert entry.LOOP.run_until_complete(entry.import_plugins(report)) == 0
assert "broken" in report.warnings[0][1], report.results
assert configuration_summary(report)["ready"] is False
from Thunder.utils.logger import listener
listener.stop()
entry.LOOP.close()
print("CLEANUP_OK")
''')

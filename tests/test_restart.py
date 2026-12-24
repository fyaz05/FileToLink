"""/restart stops the services first, then replaces the process."""
import os
import pathlib
import subprocess
import sys
from types import SimpleNamespace

import pytest

from Thunder.bot.plugins import admin
from Thunder.utils import restart
from Thunder.utils.messages import MSG_ERROR_GENERIC

REPO = pathlib.Path(__file__).resolve().parent.parent


@pytest.fixture
def handler(monkeypatch):
    """Run /restart; returns the replies and the stored restart messages."""
    replies, stored = [], []

    async def fake_reply(_message, *, text):
        replies.append(text)
        return SimpleNamespace(id=77)

    async def add(message_id, chat_id):
        stored.append((message_id, chat_id))

    async def delete(message_id):
        stored[:] = [entry for entry in stored if entry[0] != message_id]

    monkeypatch.setattr(admin, "reply", fake_reply)
    monkeypatch.setattr(admin.db, "add_restart_message", add)
    monkeypatch.setattr(admin.db, "delete_restart_message", delete)
    monkeypatch.setattr(restart, "_stop", None)
    monkeypatch.setattr(restart, "_requested", False)
    return replies, stored


async def test_restart_begins_a_normal_shutdown_instead_of_replacing_the_process(monkeypatch, handler):
    """Regression: the process was replaced mid-request, cutting streams and skipping cleanup."""
    replies, stored = handler
    stops = []
    monkeypatch.setattr(restart.os, "execv", lambda *_args: pytest.fail("must shut down first"))
    restart.arm(lambda: stops.append(1))

    await admin.restart_bot(None, SimpleNamespace(chat=SimpleNamespace(id=999)))

    assert stops == [1]
    assert restart.restart_requested()
    assert stored == [(77, 999)]
    assert MSG_ERROR_GENERIC not in replies


async def test_restart_without_a_running_service_is_reported(handler):
    replies, stored = handler
    await admin.restart_bot(None, SimpleNamespace(chat=SimpleNamespace(id=999)))
    assert replies[-1] == MSG_ERROR_GENERIC
    assert stored == []
    assert not restart.restart_requested()


@pytest.mark.parametrize("bash", ["/bin/bash", None])
def test_exec_restart_uses_the_script_when_it_can_and_keeps_flags(monkeypatch, bash):
    calls = []
    monkeypatch.setattr(restart, "_flush_for_exec", lambda: calls.append("flush"))
    monkeypatch.setattr(restart.os, "chdir", lambda path: calls.append(pathlib.Path(path)))
    monkeypatch.setattr(restart.os, "execv", lambda exe, argv: calls.append((exe, argv)))
    monkeypatch.setattr(restart.sys, "argv", ["Thunder", "--verbose"])
    monkeypatch.setattr(restart.shutil, "which", lambda _name: bash)

    restart.exec_restart()

    direct = (sys.executable, [sys.executable, "-m", "Thunder", "--verbose"])
    script = ("/bin/bash", ["bash", str(REPO / "thunder.sh"), "--verbose"])
    assert calls[:3] == [REPO, "flush", script if bash and os.name != "nt" else direct]


@pytest.mark.parametrize("busy_seconds", [0.3, 1.5])
def test_a_full_log_queue_does_not_stop_the_restart(tmp_path, busy_seconds):
    """Regression: queue.Full escaped before the process was replaced, so the bot stayed down."""
    code = (
        "import logging, sys, time\n"
        "import Thunder.utils.logger as lg\n"
        "from Thunder.utils import restart\n"
        "class Busy(logging.Handler):\n"
        "    def emit(self, record):\n"
        f"        time.sleep({busy_seconds})\n"
        "lg.SENTINEL_TIMEOUT_SECONDS = 0.8\n"
        "lg.listener.handlers = (Busy(),)\n"
        "record = logging.makeLogRecord({'msg': 'x', 'levelno': 40})\n"
        "lg.log_queue.put(record)\n"
        "while not lg.log_queue.empty():\n"
        "    time.sleep(0.01)\n"
        "lg.log_queue.maxsize = 1\n"
        "lg.log_queue.put(record)\n"
        "def execv(*_args):\n"
        "    print('replaced', flush=True)\n"
        "    restart.os._exit(0)\n"
        "restart.os.execv = execv\n"
        "restart.exec_restart()\n"
    )
    env = {**os.environ, "LOG_DIR": str(tmp_path / "logs")}
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=REPO, env=env, capture_output=True, text=True, timeout=30)
    assert "replaced" in result.stdout, result.stderr


END_TO_END = r'''
import asyncio
import contextlib
import runpy
import signal
import socket
import sys
from types import SimpleNamespace

with socket.create_server(("127.0.0.1", 0)) as probe:
    port = probe.getsockname()[1]
import os
os.environ.update(PORT=str(port), BIND_ADDRESS="127.0.0.1", FQDN="127.0.0.1", HAS_SSL="False", HIDE_PORT="False")

import Thunder
import pyrogram

events = []
scenario = sys.argv[1]
STOPPED_AT_ONCE = {"terminated-at-once": signal.SIGTERM, "interrupted-at-once": signal.SIGINT}


async def start(self):
    self.me = SimpleNamespace(id=1, username="bot", first_name="Bot")
    self.is_connected = self.is_initialized = True


async def stop(self, *_args, **_kwargs):
    events.append("stopped")
    if scenario == "terminated-after-restart":
        signal.raise_signal(signal.SIGTERM)
    if scenario == "restart-after-terminated":
        events.append("accepted" if restart.request_restart() else "refused")
    self.is_connected = self.is_initialized = False
    if scenario == "interrupted-after-restart":
        signal.raise_signal(signal.SIGINT)


pyrogram.Client.start, pyrogram.Client.stop = start, stop

from Thunder.utils import commands, preflight, restart
from Thunder.utils.database import db


def returns(value):
    async def call(*_args, **_kwargs):
        return value
    return call


preflight.check_database = preflight.check_shortener = returns([])
preflight.verify_configuration = preflight.sample_message_id = returns(None)
db.get_restart_message = returns(None)
db.ensure_indexes = returns(True)
commands.set_commands = returns(False)


def execv(_exe, _argv):
    events.append("replaced")
    raise SystemExit  # The real call never returns.


restart.os.execv = execv
real_idle = pyrogram.idle


async def idle():
    if scenario == "restart-after-terminated":
        asyncio.get_running_loop().call_soon(signal.raise_signal, signal.SIGTERM)
    elif scenario in STOPPED_AT_ONCE:
        def restart_then_stop():
            assert restart.request_restart()
            signal.raise_signal(STOPPED_AT_ONCE[scenario])
        asyncio.get_running_loop().call_soon(restart_then_stop)
    else:
        assert restart.request_restart()
    await real_idle()


pyrogram.idle = idle
sys.argv = ["Thunder"]
with contextlib.suppress(SystemExit):
    runpy.run_module("Thunder", run_name="__main__")
print("EVENTS", events)
'''


@pytest.mark.parametrize(("scenario", "events"), [
    ("restart", ["stopped", "replaced"]),
    ("terminated-after-restart", ["stopped"]),
    ("interrupted-after-restart", ["stopped"]),
    ("restart-after-terminated", ["stopped", "refused"]),
    ("terminated-at-once", ["stopped"]),
    ("interrupted-at-once", ["stopped"]),
])
def test_the_running_bot_is_replaced_only_when_nobody_asked_it_to_stop(tmp_path, scenario, events):
    """Regression: /restart during a service manager's shutdown started the bot again."""
    env = {**os.environ, "LOG_DIR": str(tmp_path / "logs"), "SESSION_DIR": str(tmp_path / "sessions"),
           "SLEEP_THRESHOLD": "600"}
    result = subprocess.run(
        [sys.executable, "-c", END_TO_END, scenario], cwd=REPO, env=env,
        capture_output=True, timeout=60, encoding="utf-8", errors="replace")
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"EVENTS {events}" in result.stdout
    assert "Bot commands could not be set" in result.stdout
    assert "Bot commands set successfully" not in result.stdout
    assert "SLEEP_THRESHOLD is 600" in result.stdout

"""/restart stops the services first, then replaces the process."""
import os
import pathlib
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

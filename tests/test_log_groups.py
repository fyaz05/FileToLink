"""Bulk log warnings collapse into summaries without hiding anything else."""
import logging
import queue
from logging.handlers import QueueHandler

import pytest

from Thunder.utils.log_groups import WINDOW_SECONDS, LogGrouper
from Thunder.utils.logger import _Listener

SESSION = "pyrogram.session.session"
CLIENT = "pyrogram.client"
CLOSED = "Connection closed by the server"


def flood(bot, wait, query="upload.GetFile"):
    return f'[{bot}] Waiting for {wait} seconds before continuing (required by "{query}")'


class Clock:
    now = 0.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def grouper(clock):
    return LogGrouper(clock)


def admit(grouper, message, name=SESSION, level=logging.WARNING):
    return grouper.admit(logging.LogRecord(name, level, "", 0, message, None, None))


def summaries(grouper):
    return [record.getMessage() for record in grouper.flush()]


def test_repeats_become_one_summary(grouper, clock):
    assert admit(grouper, CLOSED)
    assert admit(grouper, flood("2", 1), CLIENT)
    assert not admit(grouper, CLOSED)
    assert not admit(grouper, flood("4", 3), CLIENT)
    assert not admit(grouper, flood("Web Streamer", 2), CLIENT)
    clock.now = WINDOW_SECONDS
    assert grouper.remaining() == 0
    assert summaries(grouper) == [
        "Telegram repeats, last 60s: connections closed: 1, flood waits: 2, longest wait: 3s, bots waiting: 3"]


@pytest.mark.parametrize(("name", "message"), [
    (SESSION, '[2] Retrying "upload.GetFile" (attempt 9/10) due to: lost'),
    (CLIENT, '[2] Retrying "upload.GetFile" in 4 seconds due to: busy'),
    ("pyrogram.connection.connection", "Unable to connect due to network issues: timed out"),
    ("pyrogram.connection.connection", "Connection failed! Trying again..."),
    (SESSION, "Session start attempt 3 failed, retrying in 4s: timed out"),
    (SESSION, "Session start attempt 4 flood-limited, retrying in 9s"),
    (CLIENT, "Media pool for DC 4 is short by 2 session(s): timed out"),
    (SESSION, "Server sent transport error: 429 (transport flood)"),
    ("ThunderBot", "Queue full, request for user 5 rejected."),
    ("ThunderBot", "Stream refused: all bots are at capacity"),
    ("ThunderBot", "Queue limit reached, request for user 5 rejected."),
])
def test_each_bulk_warning_is_grouped(grouper, name, message):
    assert admit(grouper, message, name)
    assert not admit(grouper, message, name)
    assert len(summaries(grouper)) == 1


@pytest.mark.parametrize(("name", "message", "level"), [
    (SESSION, "Session restart failed: lost", logging.ERROR),
    (SESSION, CLOSED, logging.ERROR),
    (SESSION, flood("2", 5, "messages.SendMessage"), logging.WARNING),
    ("ThunderBot", "Client 1 stalled for message 7 after 0 bytes; continuing on client 2", logging.WARNING),
    ("other", CLOSED, logging.WARNING),
])
def test_other_records_always_pass(grouper, name, message, level):
    assert all(admit(grouper, message, name, level) for _ in range(3))
    assert grouper.remaining() is None


def test_each_user_is_reported_separately(grouper):
    first, second = (f"Queue full, request for user {user} rejected." for user in (5, 6))
    assert admit(grouper, first, "ThunderBot")
    assert admit(grouper, second, "ThunderBot")
    assert not admit(grouper, first, "ThunderBot")
    assert summaries(grouper) == [f"{first} (1 more in 0s)"]


def test_a_new_network_error_is_not_hidden_by_an_earlier_one(grouper):
    """Regression: only the first reason was ever shown."""
    for reason in ("timed out", "No route to host"):
        assert admit(grouper, f"Unable to connect due to network issues: {reason}", "pyrogram.connection.connection")


def test_an_ongoing_burst_logs_only_summaries_until_a_quiet_window(grouper):
    admit(grouper, CLOSED)
    admit(grouper, CLOSED)
    assert len(summaries(grouper)) == 1
    assert not admit(grouper, CLOSED)
    assert len(summaries(grouper)) == 1
    assert summaries(grouper) == []
    assert grouper.remaining() is None
    assert admit(grouper, CLOSED)


class Capture(logging.Handler):
    def __init__(self):
        super().__init__()
        self.lines = queue.Queue()

    def emit(self, record):
        self.lines.put(record.getMessage())


@pytest.fixture
def pipeline():
    """A logger writing through a real listener thread."""
    records = queue.Queue()
    capture = Capture()
    listener = _Listener(records, capture)
    log = logging.getLogger(SESSION)
    handler = QueueHandler(records)
    log.addHandler(handler)
    yield log, listener, capture.lines
    log.removeHandler(handler)
    listener.stop()


def test_the_summary_is_written_without_further_records(pipeline, monkeypatch):
    monkeypatch.setattr("Thunder.utils.log_groups.WINDOW_SECONDS", 0.2)
    log, listener, lines = pipeline
    log.warning(CLOSED)
    log.warning(CLOSED)
    listener.start()
    assert lines.get(timeout=5) == CLOSED
    assert "connections closed: 1" in lines.get(timeout=5)


def test_stopping_writes_the_pending_summary(pipeline):
    log, listener, lines = pipeline
    listener.start()
    for _ in range(3):
        log.warning("Connection closed by the %s", "server")
    listener.stop()
    assert lines.get_nowait() == CLOSED
    assert "connections closed: 2" in lines.get_nowait()
    assert lines.empty()

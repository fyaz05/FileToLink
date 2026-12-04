"""Inline-keyboard callbacks: malformed data must reach the user as an alert, never as a crash."""
from typing import cast

import pytest
from pyrogram.client import Client
from pyrogram.errors import QueryIdInvalid
from pyrogram.types import CallbackQuery

from Thunder.bot.plugins import callbacks

ERROR_ALERT = "An error occurred. Please try again."
_MISSING = object()


class FakeMessage:
    def __init__(self):
        self.edits = []

    async def edit_text(self, text, **kwargs):
        self.edits.append(text)


class FakeCallbackQuery:
    def __init__(self, data, message=_MISSING):
        self.data = data
        self.message = FakeMessage() if message is _MISSING else message
        self.answers = []

    async def answer(self, text=None, **kwargs):
        self.answers.append((text, kwargs))


async def run(query):
    await callbacks.cancel_broadcast(cast(Client, object()), cast(CallbackQuery, query))
    return query


async def test_a_known_broadcast_is_cancelled_and_the_message_edited():
    callbacks.broadcast_ids["abc123"] = {"cancelled": False}
    try:
        query = await run(FakeCallbackQuery("cancel_abc123"))
        assert callbacks.broadcast_ids["abc123"]["cancelled"] is True
        assert len(query.message.edits) == 1
        assert "abc123" in query.message.edits[0]
        assert query.answers == []
    finally:
        callbacks.broadcast_ids.pop("abc123", None)


async def test_an_unknown_broadcast_only_alerts():
    query = await run(FakeCallbackQuery("cancel_deadbeef"))
    assert query.message.edits == []
    assert len(query.answers) == 1
    assert "deadbeef" in query.answers[0][0]
    assert query.answers[0][1] == {"show_alert": True}


async def test_data_without_a_separator_alerts_instead_of_raising():
    query = await run(FakeCallbackQuery("cancel"))
    assert query.message.edits == []
    assert query.answers == [(ERROR_ALERT, {"show_alert": True})]


async def test_non_string_data_alerts_instead_of_raising():
    for data in (None, b"cancel_abc123"):
        query = await run(FakeCallbackQuery(data))
        assert query.message.edits == []
        assert query.answers == [(ERROR_ALERT, {"show_alert": True})]


@pytest.mark.parametrize("handler", [
    callbacks.help_callback,
    callbacks.about_callback,
    callbacks.restart_broadcast_callback,
])
async def test_inline_callback_without_a_message_answers_only_once(monkeypatch, handler):
    async def allow_owner(_client, _update):
        return True

    monkeypatch.setattr(callbacks, "owner_only", allow_owner)
    query = FakeCallbackQuery("action", message=None)
    await handler(cast(Client, object()), cast(CallbackQuery, query))
    assert query.answers == [(ERROR_ALERT, {"show_alert": True})]


async def test_error_alert_failure_is_caught():
    class FailingAnswerQuery(FakeCallbackQuery):
        async def answer(self, text=None, **kwargs):
            raise QueryIdInvalid

    query = FailingAnswerQuery("cancel", message=None)
    await run(query)

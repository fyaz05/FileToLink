"""Inline-keyboard callbacks: malformed data must reach the user as an alert, never as a crash."""
from types import SimpleNamespace
from typing import cast

import pytest
from pyrogram.client import Client
from pyrogram.errors import MessageNotModified, QueryIdInvalid
from pyrogram.types import CallbackQuery

from Thunder.bot.plugins import callbacks
from Thunder.utils.messages import MSG_BROADCAST_CANCEL
from Thunder.vars import Var

ERROR_ALERT = "An error occurred. Please try again."
_MISSING = object()


class FakeMessage:
    def __init__(self):
        self.edits = []

    async def edit_text(self, text, **kwargs):
        self.edits.append(text)


class FakeCallbackQuery:
    def __init__(self, data, message=_MISSING, from_user=_MISSING):
        self.data = data
        self.message = FakeMessage() if message is _MISSING else message
        self.from_user = SimpleNamespace(id=Var.OWNER_ID) if from_user is _MISSING else from_user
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
        assert query.answers == [(None, {})]
    finally:
        callbacks.broadcast_ids.pop("abc123", None)


async def test_non_owner_cannot_cancel_broadcast():
    callbacks.broadcast_ids["abc123"] = {"cancelled": False}
    try:
        query = await run(FakeCallbackQuery("cancel_abc123", from_user=SimpleNamespace(id=Var.OWNER_ID + 1)))
        assert callbacks.broadcast_ids["abc123"]["cancelled"] is False
        assert query.message.edits == []
        assert len(query.answers) == 1
        assert query.answers[0][1] == {"show_alert": True}
    finally:
        callbacks.broadcast_ids.pop("abc123", None)


async def test_cancel_broadcast_ignores_message_not_modified():
    class NotModifiedMessage(FakeMessage):
        async def edit_text(self, text, **kwargs):
            raise MessageNotModified

    callbacks.broadcast_ids["abc123"] = {"cancelled": False}
    try:
        query = await run(FakeCallbackQuery("cancel_abc123", message=NotModifiedMessage()))
        assert callbacks.broadcast_ids["abc123"]["cancelled"] is True
        assert query.answers == [(None, {})]
    finally:
        callbacks.broadcast_ids.pop("abc123", None)


async def test_an_unknown_broadcast_only_alerts():
    query = await run(FakeCallbackQuery("cancel_deadbeef"))
    assert query.message.edits == []
    assert query.answers == [("Broadcast deadbeef is no longer active.", {"show_alert": True})]
    assert query.answers[0][0] != ERROR_ALERT
    assert query.answers[0][0] != MSG_BROADCAST_CANCEL.format(broadcast_id="deadbeef")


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


async def test_cancel_broadcast_edits_message_when_answer_raises_query_id_invalid():
    class ExpiredAnswerQuery(FakeCallbackQuery):
        async def answer(self, text=None, **kwargs):
            self.answers.append((text, kwargs))
            raise QueryIdInvalid

    callbacks.broadcast_ids["abc123"] = {"cancelled": False}
    try:
        query = await run(ExpiredAnswerQuery("cancel_abc123"))
        assert callbacks.broadcast_ids["abc123"]["cancelled"] is True
        assert query.answers == [(None, {})]
        assert len(query.message.edits) == 1
        assert "abc123" in query.message.edits[0]
    finally:
        callbacks.broadcast_ids.pop("abc123", None)


async def test_cancel_broadcast_edit_failure_does_not_answer_twice():
    class BrokenEditMessage(FakeMessage):
        async def edit_text(self, text, **kwargs):
            raise RuntimeError("edit failed")

    callbacks.broadcast_ids["abc123"] = {"cancelled": False}
    try:
        query = await run(FakeCallbackQuery("cancel_abc123", message=BrokenEditMessage()))
        assert callbacks.broadcast_ids["abc123"]["cancelled"] is True
        assert query.answers == [(None, {})]
    finally:
        callbacks.broadcast_ids.pop("abc123", None)


async def test_cancel_broadcast_active_without_message_alerts_without_cancelling():
    callbacks.broadcast_ids["abc123"] = {"cancelled": False}
    try:
        query = await run(FakeCallbackQuery("cancel_abc123", message=None))
        assert callbacks.broadcast_ids["abc123"]["cancelled"] is False
        assert query.answers == [(ERROR_ALERT, {"show_alert": True})]
    finally:
        callbacks.broadcast_ids.pop("abc123", None)


async def test_cancel_broadcast_edits_message_when_answer_fails():
    class FailingAnswerQuery(FakeCallbackQuery):
        async def answer(self, text=None, **kwargs):
            self.answers.append((text, kwargs))
            raise RuntimeError("flood exhausted")

    callbacks.broadcast_ids["abc123"] = {"cancelled": False}
    try:
        query = await run(FailingAnswerQuery("cancel_abc123"))
        assert callbacks.broadcast_ids["abc123"]["cancelled"] is True
        assert query.answers == [(None, {})]
        assert len(query.message.edits) == 1
        assert "abc123" in query.message.edits[0]
    finally:
        callbacks.broadcast_ids.pop("abc123", None)

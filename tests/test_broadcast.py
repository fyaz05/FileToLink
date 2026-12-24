"""Broadcast: who is removed, how many sends overlap, and cancelling."""
import asyncio
from types import SimpleNamespace
from typing import cast

import pytest
from pyrogram.client import Client
from pyrogram.errors import InputUserDeactivated, PeerIdInvalid, UserIsBlocked
from pyrogram.types import Message

from Thunder.utils import broadcast


async def run(monkeypatch, copy, users=1):
    """Broadcast to `users` recipients; returns (deleted IDs, final report)."""
    deleted, replies = [], []

    async def recipients():
        for user_id in range(1, users + 1):
            yield {"id": user_id}

    async def delete_user(user_id):
        deleted.append(user_id)

    async def count():
        return users

    async def cursor():
        return recipients()

    async def not_authorized(_user_id):
        return False

    async def delete():
        pass

    async def reply_text(text, **_kwargs):
        replies.append(text)
        return SimpleNamespace(delete=delete)

    monkeypatch.setattr(broadcast, "SEND_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(broadcast, "db", SimpleNamespace(
        total_users_count=count, get_all_users=cursor, delete_user=delete_user,
        is_user_authorized_strict=not_authorized))
    message = SimpleNamespace(reply_text=reply_text, reply_to_message=SimpleNamespace(copy=copy))
    await broadcast.broadcast_message(cast(Client, None), cast(Message, message))
    await asyncio.wait_for(asyncio.gather(*broadcast._background_tasks), 5)
    assert broadcast.broadcast_ids == {}
    return deleted, replies[-1]


@pytest.mark.parametrize(("error", "removed"), [
    (UserIsBlocked(), True),
    (InputUserDeactivated(), True),
    (PeerIdInvalid(), False),
    (RuntimeError("boom"), False),
])
async def test_only_users_who_are_gone_are_removed(monkeypatch, error, removed):
    """Regression: PeerIdInvalid, which a new session can cause, deleted the user."""
    async def copy(_user_id):
        raise error

    deleted, report = await run(monkeypatch, copy)
    assert deleted == ([1] if removed else [])
    assert f"**Failed Deliveries:** `{0 if removed else 1}`" in report


async def test_sends_overlap_up_to_the_limit(monkeypatch):
    active = peak = 0

    async def copy(_user_id):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.01)
        active -= 1

    _, report = await run(monkeypatch, copy, users=40)
    assert peak == broadcast.MAX_CONCURRENT_SENDS
    assert "**Successful Deliveries:** `40`" in report


async def test_cancelling_stops_new_sends(monkeypatch):
    sent = []

    async def copy(user_id):
        sent.append(user_id)
        for stats in broadcast.broadcast_ids.values():
            stats["cancelled"] = True

    _, report = await run(monkeypatch, copy, users=40)
    assert len(sent) <= broadcast.MAX_CONCURRENT_SENDS
    assert "Broadcast Cancelled" in report

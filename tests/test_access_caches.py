"""Per-request access checks: what is cached, what invalidates it, and what runs together."""
import asyncio
from types import SimpleNamespace
from typing import Any, cast

import pytest
from pyrogram.enums import ChatMemberStatus

from Thunder.utils import force_channel
from Thunder.utils.database import db
from Thunder.utils.ttl_cache import MISSING
from Thunder.vars import Var

USER = 777


class TestBanCache:
    async def test_repeat_lookups_hit_the_database_once(self, monkeypatch):
        calls = []

        async def find_one(query, *args):
            calls.append(query)
            return None

        monkeypatch.setattr(db.banned_users_col, "find_one", find_one)
        assert await db.is_user_banned(USER) is None
        assert await db.is_user_banned(USER) is None
        assert calls == [{"user_id": USER}]

    async def test_ban_and_unban_take_effect_immediately(self, monkeypatch):
        state = {"row": None}

        async def find_one(query, *args):
            return state["row"]

        async def update_one(*args, **kwargs):
            state["row"] = {"user_id": USER, "reason": "spam"}

        async def delete_one(query):
            state["row"] = None
            return SimpleNamespace(deleted_count=1)

        monkeypatch.setattr(db.banned_users_col, "find_one", find_one)
        monkeypatch.setattr(db.banned_users_col, "update_one", update_one)
        monkeypatch.setattr(db.banned_users_col, "delete_one", delete_one)
        assert await db.is_user_banned(USER) is None
        await db.add_banned_user(USER, reason="spam")
        assert (await db.is_user_banned(USER) or {}).get("reason") == "spam"
        assert await db.remove_banned_user(USER) is True
        assert await db.is_user_banned(USER) is None

    async def test_errors_are_not_cached(self, monkeypatch):
        async def boom(query, *args):
            raise RuntimeError("database down")

        monkeypatch.setattr(db.banned_users_col, "find_one", boom)
        with pytest.raises(RuntimeError):
            await db.is_user_banned(USER)

        async def found(query, *args):
            return {"user_id": USER}

        monkeypatch.setattr(db.banned_users_col, "find_one", found)
        assert await db.is_user_banned(USER) == {"user_id": USER}

    async def test_lookup_racing_an_unban_is_not_cached(self, monkeypatch):
        entered = asyncio.Event()
        release = asyncio.Event()

        async def slow_find(query, *args):
            entered.set()
            await release.wait()
            return {"user_id": USER}

        monkeypatch.setattr(db.banned_users_col, "find_one", slow_find)
        lookup = asyncio.create_task(db.is_user_banned(USER))
        await entered.wait()
        db.invalidate_ban_cache(USER)
        release.set()
        assert await lookup == {"user_id": USER}
        assert db._ban_cache.get(USER, MISSING) is MISSING


class TestForceChannelCache:
    @pytest.fixture
    def channel(self, monkeypatch):
        monkeypatch.setattr(Var, "FORCE_CHANNEL_ID", -100123)
        replies = []

        async def reply(*args, **kwargs):
            replies.append(args)

        monkeypatch.setattr(force_channel, "_reply_join_prompt", reply)
        return replies

    @staticmethod
    def _client(statuses):
        calls = []

        async def get_chat_member(chat_id, user_id):
            calls.append((chat_id, user_id))
            return SimpleNamespace(status=statuses.pop(0), is_member=True)

        return SimpleNamespace(get_chat_member=get_chat_member), calls

    @staticmethod
    def _message():
        return SimpleNamespace(from_user=SimpleNamespace(id=USER))

    async def test_confirmed_member_is_not_rechecked(self, channel):
        client, calls = self._client([ChatMemberStatus.MEMBER])
        assert await force_channel.force_channel_check(client, self._message()) is True
        assert await force_channel.force_channel_check(client, self._message()) is True
        assert calls == [(-100123, USER)]

    async def test_refusal_is_rechecked_so_a_new_join_counts(self, channel):
        client, calls = self._client([ChatMemberStatus.LEFT, ChatMemberStatus.MEMBER])
        assert await force_channel.force_channel_check(client, self._message()) is False
        assert await force_channel.force_channel_check(client, self._message()) is True
        assert len(calls) == 2
        assert len(channel) == 1

    async def test_cached_membership_expires(self, channel, monkeypatch):
        monkeypatch.setattr(force_channel._member_cache, "ttl", 0)
        client, calls = self._client([ChatMemberStatus.MEMBER, ChatMemberStatus.LEFT])
        assert await force_channel.force_channel_check(client, self._message()) is True
        assert await force_channel.force_channel_check(client, self._message()) is False
        assert len(calls) == 2


async def test_validate_request_runs_ban_and_auth_reads_together(monkeypatch):
    from Thunder.bot.plugins import stream

    monkeypatch.setattr(Var, "TOKEN_ENABLED", False, raising=False)
    monkeypatch.setattr(Var, "FORCE_CHANNEL_ID", None)
    both_started = asyncio.Event()
    started: list[str] = []
    reads: list[str] = []

    async def wait_for_partner(name):
        started.append(name)
        reads.append(name)
        if len(started) == 2:
            both_started.set()
        await asyncio.wait_for(both_started.wait(), 1.0)

    async def ban_find(query):
        await wait_for_partner("ban")

    async def auth_find(query, *args, **kwargs):
        await wait_for_partner("auth")

    monkeypatch.setattr(db.banned_users_col, "find_one", ban_find)
    monkeypatch.setattr(db.authorized_users_col, "find_one", auth_find)
    message = SimpleNamespace(from_user=SimpleNamespace(id=USER))
    result = await stream.validate_request_common(cast(Any, SimpleNamespace()), cast(Any, message))
    assert result is Var.SHORTEN_MEDIA_LINKS
    assert sorted(reads) == ["auth", "ban"]


async def test_prefetch_does_not_duplicate_the_auth_outage_error(monkeypatch, caplog):
    from Thunder.bot.plugins import stream

    monkeypatch.setattr(Var, "TOKEN_ENABLED", False, raising=False)
    monkeypatch.setattr(Var, "FORCE_CHANNEL_ID", None)

    async def not_banned(query):
        return None

    async def down(*args, **kwargs):
        raise RuntimeError("database down")

    monkeypatch.setattr(db.banned_users_col, "find_one", not_banned)
    monkeypatch.setattr(db.authorized_users_col, "find_one", down)
    message = SimpleNamespace(from_user=SimpleNamespace(id=USER))
    result = await stream.validate_request_common(cast(Any, SimpleNamespace()), cast(Any, message))
    assert result is Var.SHORTEN_MEDIA_LINKS
    auth_errors = [r for r in caplog.records if "Error in allowed" in r.getMessage()]
    assert len(auth_errors) == 1


async def test_failed_ban_read_is_not_repeated(monkeypatch):
    """Regression: a database outage made the user wait for two timeouts instead of one."""
    from Thunder.bot.plugins import stream

    reads = []

    async def down(*args, **kwargs):
        reads.append(args)
        raise TimeoutError

    async def reply_text(*args, **kwargs):
        pass

    monkeypatch.setattr(db.banned_users_col, "find_one", down)
    monkeypatch.setattr(db.authorized_users_col, "find_one", down)
    message = SimpleNamespace(from_user=SimpleNamespace(id=USER), reply_text=reply_text)
    assert await stream.validate_request_common(cast(Any, None), cast(Any, message)) is None
    assert len(reads) == 2, "one ban read and one authorization read"

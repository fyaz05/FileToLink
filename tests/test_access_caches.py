"""Per-request access checks: what is cached and what invalidates it."""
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


@pytest.mark.parametrize(("tokens_on", "shorten", "ban_cached", "reads"), [
    (False, False, True, 0),
    (True, False, True, 1),
    (False, True, True, 1),
    (True, True, False, 1),
])
async def test_database_outage_costs_one_timeout(monkeypatch, tokens_on, shorten, ban_cached, reads):
    """Regression: a prefetch and the check after it each waited for the database to time out."""
    from Thunder.bot.plugins import stream

    monkeypatch.setattr(Var, "TOKEN_ENABLED", tokens_on, raising=False)
    monkeypatch.setattr(Var, "SHORTEN_MEDIA_LINKS", shorten)
    monkeypatch.setattr(Var, "FORCE_CHANNEL_ID", None)
    calls = []

    async def down(*args, **kwargs):
        calls.append(args)
        raise TimeoutError

    async def reply_text(*args, **kwargs):
        pass

    monkeypatch.setattr(db.banned_users_col, "find_one", down)
    monkeypatch.setattr(db.authorized_users_col, "find_one", down)
    if ban_cached:
        db._ban_cache.set(USER, None)
    message = SimpleNamespace(from_user=SimpleNamespace(id=USER), reply_text=reply_text)
    result = await stream.validate_request_common(cast(Any, None), cast(Any, message))
    assert result is (None if tokens_on else shorten)
    assert len(calls) == reads


class TestChannelBanCache:
    async def test_lookups_are_cached_and_bans_apply_at_once(self, monkeypatch):
        rows, lookups = {}, []

        async def find_one(query, *_args):
            lookups.append(query)
            return rows.get(query["channel_id"])

        async def update_one(query, *_args, **_kwargs):
            rows[query["channel_id"]] = {"channel_id": query["channel_id"]}

        async def delete_one(query):
            return SimpleNamespace(deleted_count=int(rows.pop(query["channel_id"], None) is not None))

        monkeypatch.setattr(db, "banned_channels_col", SimpleNamespace(
            find_one=find_one, update_one=update_one, delete_one=delete_one))
        assert [await db.is_channel_banned(-5) for _ in range(3)] == [None] * 3
        assert len(lookups) == 1
        await db.add_banned_channel(-5)
        assert await db.is_channel_banned(-5) is not None
        assert await db.remove_banned_channel(-5) is True
        assert await db.is_channel_banned(-5) is None


class TestKnownUsers:
    @pytest.fixture
    def users(self, monkeypatch):
        """A users collection that counts its calls."""
        rows, calls = set(), []

        async def update_one(query, *_args, **_kwargs):
            calls.append("write")
            new = query["id"] not in rows
            rows.add(query["id"])
            return SimpleNamespace(upserted_id="new" if new else None)

        async def find_one(query, *_args):
            calls.append("read")
            return {"_id": 1} if query["id"] in rows else None

        async def delete_one(query):
            rows.discard(query["id"])

        monkeypatch.setattr(db, "col", SimpleNamespace(
            update_one=update_one, find_one=find_one, delete_one=delete_one))
        return calls

    async def test_a_known_user_costs_no_database_call(self, users):
        assert [await db.add_user(USER) for _ in range(3)] == [True, False, False]
        assert await db.is_user_exist(USER) is True
        assert users == ["write"]

    async def test_an_unknown_user_is_looked_up_every_time(self, users):
        assert [await db.is_user_exist(USER) for _ in range(2)] == [False, False]
        assert users == ["read", "read"]

    async def test_a_removed_user_registers_again(self, users):
        await db.add_user(USER)
        await db.delete_user(USER)
        assert await db.add_user(USER) is True

    @pytest.mark.parametrize("lookup", ["is_user_exist", "add_user"])
    async def test_a_lookup_overtaken_by_a_deletion_is_not_cached(self, users, monkeypatch, lookup):
        """Regression: the deleted user stayed cached and was not registered again for an hour."""
        await db.add_user(USER)
        db._known_users.clear()
        answered, resume = asyncio.Event(), asyncio.Event()
        method = {"is_user_exist": "find_one", "add_user": "update_one"}[lookup]
        real = getattr(db.col, method)

        async def delayed(*args, **kwargs):
            result = await real(*args, **kwargs)
            answered.set()
            await resume.wait()
            return result

        monkeypatch.setattr(db.col, method, delayed)
        pending = asyncio.create_task(getattr(db, lookup)(USER))
        await answered.wait()
        await db.delete_user(USER)
        resume.set()
        await pending
        assert await db.add_user(USER) is True

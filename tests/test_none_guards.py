"""Optional-field guards and FloodWait edge cases."""
import asyncio
from typing import cast

import pytest
from pyrogram.client import Client
from pyrogram.enums import ChatType
from pyrogram.errors import FloodPremiumWait, FloodWait
from pyrogram.types import Chat, ChatPreview, Message, User

from Thunder.bot.plugins import admin, callbacks, common, stream
from Thunder.utils import (
    bot_utils,
    broadcast,
    decorators,
    flood_wait,
    force_channel,
    rate_limiter as rate_limiter_module,
)
from Thunder.utils.messages import (
    MSG_AUTHORIZE_USAGE,
    MSG_BAN_USAGE,
    MSG_DEAUTHORIZE_USAGE,
    MSG_ERROR_GENERIC,
    MSG_INVALID_BROADCAST_CMD,
    MSG_SHELL_USAGE,
    MSG_UNBAN_USAGE,
    MSG_WELCOME,
)
from Thunder.vars import Var


def as_client(obj) -> Client:
    return cast(Client, obj)


def as_message(obj) -> Message:
    return cast(Message, obj)


class FakeMessage:
    def __init__(self, *, command=None, from_user=None, chat=None, text=None,
                 reply_to_message=None, sender_chat=None):
        self.command = command
        self.from_user = from_user
        self.chat = chat
        self.text = text
        self.reply_to_message = reply_to_message
        self.sender_chat = sender_chat
        self.id = 10
        self.replies = []
        self.deleted = False

    async def reply_text(self, text=None, **kwargs):
        self.replies.append(text)
        return self

    async def delete(self):
        self.deleted = True


class FakeClient:
    def __init__(self, chat=None):
        self.chat = chat
        self.me = None
        self.requested = []
        self.memberships = []
        self.sent = []

    async def get_chat(self, chat_id):
        self.requested.append(chat_id)
        return self.chat

    async def get_chat_member(self, chat_id, user_id):
        self.memberships.append((chat_id, user_id))
        return None

    async def send_message(self, **kwargs):
        self.sent.append(kwargs)


class FakeStatus:
    def __init__(self):
        self.edits = []
        self.deleted = False

    async def edit_text(self, text, **kwargs):
        self.edits.append(text)

    async def delete(self):
        self.deleted = True


def record_replies(monkeypatch):
    replies = []

    async def fake_reply(message, **kwargs):
        replies.append(kwargs.get("text"))
        return message

    monkeypatch.setattr(admin, "reply", fake_reply)
    return replies


async def allow(monkeypatch):
    async def allowed(bot, msg):
        return True

    monkeypatch.setattr(common, "check_banned", allowed)


# Behaviour-changing guards

async def test_broadcast_without_a_command_list_asks_for_a_reply_instead_of_broadcasting(monkeypatch):
    replies = record_replies(monkeypatch)
    sent = []

    async def fake_broadcast(client, message, mode="all"):
        sent.append(mode)

    monkeypatch.setattr(admin, "broadcast_message", fake_broadcast)
    msg = FakeMessage(command=None, reply_to_message=object())
    await admin.broadcast_handler(as_client(object()), as_message(msg))
    assert replies == [MSG_INVALID_BROADCAST_CMD]
    assert sent == []


@pytest.mark.parametrize(("handler", "usage"), [
    (admin.authorize_command, MSG_AUTHORIZE_USAGE),
    (admin.deauthorize_command, MSG_DEAUTHORIZE_USAGE),
    (admin.ban_command, MSG_BAN_USAGE),
    (admin.unban_command, MSG_UNBAN_USAGE),
    (admin.run_shell_command, MSG_SHELL_USAGE),
])
async def test_owner_commands_without_a_command_list_show_usage(monkeypatch, handler, usage):
    replies = record_replies(monkeypatch)
    await handler(as_client(object()), as_message(FakeMessage(command=None)))
    assert replies == [usage]


@pytest.mark.parametrize("chat", [
    None,
    Chat(id=None, type=ChatType.PRIVATE),
], ids=["no-chat", "chat-without-id"])
async def test_restart_without_a_chat_is_refused(monkeypatch, chat):
    replies = record_replies(monkeypatch)
    restarts = []

    class FakeDB:
        async def add_restart_message(self, message_id, chat_id):
            restarts.append((message_id, chat_id))

    monkeypatch.setattr(admin, "db", FakeDB())
    # Without the guard the handler reaches the process-replacing calls; keep them inert.
    monkeypatch.setattr(admin, "_flush_for_exec", lambda: None)
    monkeypatch.setattr(admin.os, "chdir", lambda path: None)
    monkeypatch.setattr(admin.os, "execv", lambda file, args: None)
    await admin.restart_bot(as_client(object()), as_message(FakeMessage(chat=chat)))
    assert replies == [MSG_ERROR_GENERIC]
    assert restarts == []


async def test_an_anonymous_sender_cannot_activate_a_token(monkeypatch):
    await allow(monkeypatch)

    class FakeTokenCol:
        def __init__(self):
            self.updates = []

        async def find_one(self, query):
            return {"token": "tok", "user_id": 7}

        async def update_one(self, query, update):
            self.updates.append((query, update))

    class FakeDB:
        def __init__(self, token_col):
            self.token_col = token_col

    token_col = FakeTokenCol()
    monkeypatch.setattr(common, "db", FakeDB(token_col))

    msg = FakeMessage(command=["start", "tok"], from_user=None)
    await common.start_command(as_client(object()), as_message(msg))
    assert len(msg.replies) == 1
    assert "not for your account" in msg.replies[0]
    assert token_col.updates == []


async def test_start_without_a_command_list_still_sends_the_welcome(monkeypatch):
    await allow(monkeypatch)

    async def no_force_channel(bot):
        return None, None

    monkeypatch.setattr(common, "get_force_info", no_force_channel)
    msg = FakeMessage(command=None)
    await common.start_command(as_client(object()), as_message(msg))
    assert msg.replies == [MSG_WELCOME.format(user_name="Unknown")]


async def test_dc_without_text_falls_back_to_the_sender(monkeypatch):
    await allow(monkeypatch)

    async def force_ok(bot, msg):
        return True

    async def fake_send_user_dc(msg, user):
        seen.append(user)

    seen = []
    monkeypatch.setattr(common, "force_channel_check", force_ok)
    monkeypatch.setattr(common, "send_user_dc", fake_send_user_dc)
    user = User(id=5, first_name="Ada")
    msg = FakeMessage(text=None, from_user=user)
    await common.dc_command(as_client(object()), as_message(msg))
    assert seen == [user]


# Guards eliminating swallowed-exception error logs and type-unsafe fallbacks

async def test_authorize_without_a_sender_is_refused(monkeypatch):
    replies = record_replies(monkeypatch)
    calls = []
    errors = []

    async def fake_authorize(user_id, authorized_by):
        calls.append((user_id, authorized_by))
        return True

    monkeypatch.setattr(admin, "authorize", fake_authorize)
    monkeypatch.setattr(admin.logger, "error", lambda *a, **kw: errors.append(a))
    msg = FakeMessage(command=["authorize", "42"], from_user=None)
    await admin.authorize_command(as_client(object()), as_message(msg))
    assert replies == [MSG_ERROR_GENERIC]
    assert calls == []
    assert errors == []


async def test_no_notification_is_sent_without_a_chat(monkeypatch):
    bot = FakeClient()
    estimate_calls = []
    errors = []

    async def fake_estimate(*args, **kwargs):
        estimate_calls.append(args)
        return 60.0

    monkeypatch.setattr(rate_limiter_module.rate_limiter, "estimate_wait_time", fake_estimate)
    monkeypatch.setattr(rate_limiter_module.logger, "error", lambda msg, *a, **kw: errors.append(msg))
    msg = FakeMessage(from_user=User(id=5, first_name="Ada"), chat=None)
    result = await rate_limiter_module._send_notification(
        as_client(bot), as_message(msg), "wait {wait_estimate}", "fid")
    assert result is None
    assert bot.sent == []
    assert estimate_calls == []
    assert any("no chat ID" in err for err in errors)


async def test_log_newusr_replaces_missing_first_name(monkeypatch):
    class FakeDB:
        async def add_user(self, uid):
            return True

    cli = FakeClient()
    monkeypatch.setattr(bot_utils, "db", FakeDB())
    monkeypatch.setattr(Var, "BIN_CHANNEL", -100999)
    await bot_utils.log_newusr(as_client(cli), 42, None)
    assert len(cli.sent) == 1
    assert "None" not in cli.sent[0]["text"]
    assert "Unknown" in cli.sent[0]["text"]


async def test_a_chat_preview_yields_no_join_button(monkeypatch):
    errors = []
    preview = ChatPreview(title="Preview", type=ChatType.CHANNEL.value, members_count=0)
    cli = FakeClient(preview)
    monkeypatch.setattr(Var, "FORCE_CHANNEL_ID", -100123)
    monkeypatch.setattr(force_channel, "_force_link", None)
    monkeypatch.setattr(force_channel, "_force_title", None)
    monkeypatch.setattr(force_channel.logger, "error", lambda *a, **kw: errors.append(a))
    assert await callbacks.get_force_channel_button(as_client(cli)) is None
    assert cli.requested == [-100123]
    assert errors == []


async def test_a_chat_preview_yields_no_force_info(monkeypatch):
    errors = []
    preview = ChatPreview(title="Preview", type=ChatType.CHANNEL.value, members_count=0)
    cli = FakeClient(preview)
    monkeypatch.setattr(Var, "FORCE_CHANNEL_ID", -100123)
    monkeypatch.setattr(force_channel, "_force_link", None)
    monkeypatch.setattr(force_channel, "_force_title", None)
    monkeypatch.setattr(force_channel.logger, "error", lambda *a, **kw: errors.append(a))
    assert await force_channel.get_force_info(as_client(cli)) == (None, None)
    assert cli.requested == [-100123]
    assert errors == []


async def test_a_full_chat_still_yields_a_join_button(monkeypatch):
    chat = Chat(id=-100123, type=ChatType.CHANNEL, title="Chan",
                invite_link="https://t.me/+abc")
    cli = FakeClient(chat)
    monkeypatch.setattr(Var, "FORCE_CHANNEL_ID", -100123)
    monkeypatch.setattr(force_channel, "_force_link", None)
    monkeypatch.setattr(force_channel, "_force_title", None)
    button = await callbacks.get_force_channel_button(as_client(cli))
    assert button is not None
    assert button[0].url == "https://t.me/+abc"
    assert "Chan" in button[0].text


async def test_a_full_chat_still_yields_force_info(monkeypatch):
    chat = Chat(id=-100123, type=ChatType.CHANNEL, title="Chan",
                username="chan")
    cli = FakeClient(chat)
    monkeypatch.setattr(Var, "FORCE_CHANNEL_ID", -100123)
    monkeypatch.setattr(force_channel, "_force_link", None)
    monkeypatch.setattr(force_channel, "_force_title", None)
    assert await force_channel.get_force_info(as_client(cli)) == ("https://t.me/chan", "Chan")


# Stream handlers and FloodWait edge cases

NO_CHAT = [None, Chat(id=None, type=ChatType.SUPERGROUP)]
NO_CHAT_IDS = ["no-chat", "chat-without-id"]


def stub_link_handler(monkeypatch, *, user_exists):
    async def no_shortener(client, message):
        return False

    async def run_now(bot, message, handler, *args, **kwargs):
        await handler(bot, message, *args, **kwargs)

    class FakeDB:
        async def is_user_exist(self, user_id):
            return user_exists

    monkeypatch.setattr(stream, "validate_request_common", no_shortener)
    monkeypatch.setattr(stream, "handle_rate_limited_request", run_now)
    monkeypatch.setattr(stream, "db", FakeDB())


@pytest.mark.parametrize("chat", NO_CHAT, ids=NO_CHAT_IDS)
async def test_a_link_request_without_a_chat_id_is_ignored(monkeypatch, chat):
    validate_calls = []

    async def fail_if_called(client, message):
        validate_calls.append(message)
        return False

    async def run_now(bot, message, handler, *args, **kwargs):
        await handler(bot, message, *args, **kwargs)

    admin_calls = []

    async def not_admin(client, chat_id):
        admin_calls.append(chat_id)
        return False

    monkeypatch.setattr(stream, "validate_request_common", fail_if_called)
    monkeypatch.setattr(stream, "handle_rate_limited_request", run_now)
    monkeypatch.setattr(stream, "is_admin", not_admin)
    msg = FakeMessage(chat=chat, from_user=User(id=5, first_name="Ada"))
    await stream.link_handler(as_client(object()), as_message(msg))
    assert msg.replies == []
    assert validate_calls == []
    assert admin_calls == []


async def test_a_link_request_before_the_client_is_started_is_ignored(monkeypatch):
    stub_link_handler(monkeypatch, user_exists=False)
    msg = FakeMessage(chat=Chat(id=-100123, type=ChatType.SUPERGROUP),
                      from_user=User(id=5, first_name="Ada"))
    await stream.link_handler(as_client(FakeClient()), as_message(msg))
    assert msg.replies == []


@pytest.mark.parametrize("chat", [None, Chat(id=None, type=ChatType.CHANNEL)],
                         ids=NO_CHAT_IDS)
async def test_a_channel_post_without_a_chat_id_is_ignored(monkeypatch, chat):
    class FakeDB:
        def __init__(self):
            self.checked = []

        async def is_channel_banned(self, chat_id):
            self.checked.append(chat_id)
            return None

    db = FakeDB()
    monkeypatch.setattr(Var, "CHANNEL", True)
    monkeypatch.setattr(stream, "db", db)
    msg = FakeMessage(chat=chat)
    await stream.channel_receive_handler(as_client(object()), as_message(msg))
    assert db.checked == []


@pytest.mark.parametrize("chat", NO_CHAT, ids=NO_CHAT_IDS)
async def test_a_batch_without_a_chat_id_is_ignored(monkeypatch, chat):
    fetched = []

    async def fake_fetch_messages(*args, **kwargs):
        fetched.append((args, kwargs))
        return []

    monkeypatch.setattr(stream, "fetch_messages", fake_fetch_messages)
    bot = FakeClient()
    status = FakeStatus()
    msg = FakeMessage(chat=chat, from_user=User(id=5, first_name="Ada"))
    await stream.process_batch(
        as_client(bot), as_message(msg), 1, 2, as_message(status), False)
    assert status.edits == []
    assert status.deleted is True
    assert fetched == []
    assert bot.sent == []
    assert msg.replies == []


async def test_a_batch_fetch_failure_counts_every_file_as_failed(monkeypatch):
    from Thunder.utils.messages import MSG_PROCESSING_RESULT

    async def broken_fetch(*_args, **_kwargs):
        raise RuntimeError("fetch failed")

    monkeypatch.setattr(stream, "fetch_messages", broken_fetch)
    bot = FakeClient()
    status = FakeStatus()
    msg = FakeMessage(chat=Chat(id=50, type=ChatType.PRIVATE),
                      from_user=User(id=5, first_name="Ada"))
    await stream.process_batch(
        as_client(bot), as_message(msg), 1, 2, as_message(status), False)

    assert status.edits[-1] == MSG_PROCESSING_RESULT.format(processed=0, total=2, failed=2)


def stub_single_pipeline(monkeypatch, *, stored_msg=None):
    alerts = []

    async def fake_notify_own(cli, text):
        alerts.append(text)

    async def fake_canonical(file_msg, forward):
        return None, (stored_msg if stored_msg is not None else FakeMessage()), False

    async def fake_gen_links(message, shortener=None):
        return {"media_name": "n", "media_size": "1 B",
                "online_link": "https://o", "stream_link": "https://s"}

    monkeypatch.setattr(stream, "notify_own", fake_notify_own)
    monkeypatch.setattr(stream, "get_or_create_canonical_file", fake_canonical)
    monkeypatch.setattr(stream, "gen_links", fake_gen_links)
    return alerts


async def test_a_file_request_without_a_chat_is_skipped_and_cleans_status(monkeypatch):
    alerts = stub_single_pipeline(monkeypatch)
    status = FakeStatus()
    msg = FakeMessage(chat=None, from_user=User(id=5, first_name="Ada"))
    result = await stream.process_single(
        as_client(FakeClient()), as_message(msg), as_message(FakeMessage()),
        as_message(status), False)
    assert result is None
    assert status.deleted is True
    assert msg.replies == []
    assert alerts == []


async def test_a_source_without_a_sender_or_a_chat_sends_no_channel_links(monkeypatch):
    alerts = stub_single_pipeline(monkeypatch)
    channel_calls = []

    async def record_channel_links(*args, **kwargs):
        channel_calls.append((args, kwargs))

    monkeypatch.setattr(stream, "send_channel_links", record_channel_links)
    msg = FakeMessage(chat=Chat(id=-100123, type=ChatType.SUPERGROUP),
                      from_user=User(id=5, first_name="Ada"))
    result = await stream.process_single(
        as_client(FakeClient()), as_message(msg), as_message(FakeMessage()),
        None, False, original_request_msg=as_message(FakeMessage(chat=None)))
    assert result is not None
    assert channel_calls == []
    assert msg.replies == []
    assert alerts == []


async def test_channel_links_attribute_to_original_request_chat(monkeypatch):
    alerts = stub_single_pipeline(monkeypatch)
    channel_calls = []

    async def record_channel_links(links, source_info, source_id, **kwargs):
        channel_calls.append((source_info, source_id))

    monkeypatch.setattr(stream, "send_channel_links", record_channel_links)
    msg = FakeMessage(chat=Chat(id=-100111, type=ChatType.SUPERGROUP))
    orig = FakeMessage(chat=Chat(id=-100222, type=ChatType.CHANNEL, title="OrigChan"))
    result = await stream.process_single(
        as_client(FakeClient()), as_message(msg), as_message(FakeMessage()),
        None, False, original_request_msg=as_message(orig))
    assert result is not None
    assert channel_calls == [("OrigChan", -100222)]
    assert alerts == []


async def test_process_single_retries_channel_links_only_once_on_flood_wait(monkeypatch):
    class AlwaysFloodMessage(FakeMessage):
        def __init__(self):
            super().__init__()
            self.attempts = 0

        async def reply_text(self, text=None, **kwargs):
            self.attempts += 1
            raise FloodWait(value=0)

    async def no_sleep(_delay):
        pass

    stored = AlwaysFloodMessage()
    stub_single_pipeline(monkeypatch, stored_msg=stored)
    monkeypatch.setattr(flood_wait.asyncio, "sleep", no_sleep)
    msg = FakeMessage(chat=Chat(id=-100123, type=ChatType.PRIVATE),
                      from_user=User(id=5, first_name="Ada"))
    result = await stream.process_single(
        as_client(FakeClient()), as_message(msg), as_message(FakeMessage()),
        None, False, original_request_msg=as_message(msg))
    assert result is None
    assert stored.attempts == 2


async def test_force_channel_check_sleeps_out_a_premium_wait(monkeypatch):
    """Regression: only FloodWait was caught, so a premium flood failed the
    membership check instead of being waited out."""
    calls = []
    slept = []

    class PremiumOnceClient:
        async def get_chat_member(self, channel_id, user_id):
            calls.append((channel_id, user_id))
            if len(calls) == 1:
                raise FloodPremiumWait(value=3)
            return object()

    async def fake_sleep(delay):
        slept.append(delay)

    monkeypatch.setattr(Var, "FORCE_CHANNEL_ID", -1001234567890)
    monkeypatch.setattr(flood_wait.asyncio, "sleep", fake_sleep)
    msg = FakeMessage(from_user=User(id=5, first_name="Ada"))
    result = await force_channel.force_channel_check(
        as_client(PremiumOnceClient()), as_message(msg))
    assert result is True
    assert len(calls) == 2
    assert slept == [3]


async def test_broadcast_cleans_up_state_when_status_retry_fails(monkeypatch):
    class FailingBroadcastMsg(FakeMessage):
        def __init__(self):
            super().__init__(reply_to_message=object())
            self.attempts = 0

        async def reply_text(self, text=None, **kwargs):
            self.attempts += 1
            if self.attempts == 1:
                raise FloodWait(value=0)
            raise RuntimeError("telegram down")

    async def no_sleep(_delay):
        pass

    monkeypatch.setattr(flood_wait.asyncio, "sleep", no_sleep)
    before = set(broadcast.broadcast_ids)
    msg = FailingBroadcastMsg()
    await broadcast.broadcast_message(as_client(FakeClient()), as_message(msg))
    assert msg.attempts == 2
    assert set(broadcast.broadcast_ids) == before


async def test_broadcast_tracks_task_and_cleans_id_on_cursor_error(monkeypatch):
    started = asyncio.Event()
    release = asyncio.Event()
    closed = False

    class BrokenCursor:
        def __aiter__(self):
            return self

        async def __anext__(self):
            started.set()
            await release.wait()
            raise RuntimeError("cursor lost")

        async def close(self):
            nonlocal closed
            closed = True

    class FakeStatus:
        def __init__(self):
            self.edits = []

        async def delete(self):
            return None

        async def edit_text(self, text):
            self.edits.append(text)

    status = FakeStatus()

    class FakeBroadcastMessage:
        reply_to_message = object()

        async def reply_text(self, *_args, **_kwargs):
            return status

    async def fake_count():
        return 1

    async def fake_cursor():
        return BrokenCursor()

    monkeypatch.setattr(broadcast.db, "total_users_count", fake_count)
    monkeypatch.setattr(broadcast.db, "get_all_users", fake_cursor)

    before_ids = set(broadcast.broadcast_ids)
    before_tasks = set(broadcast._background_tasks)
    await broadcast.broadcast_message(as_client(FakeClient()), as_message(FakeBroadcastMessage()))

    await asyncio.wait_for(started.wait(), timeout=2)
    new_tasks = set(broadcast._background_tasks) - before_tasks
    assert len(new_tasks) == 1
    assert len(broadcast.broadcast_ids) == len(before_ids) + 1

    release.set()
    await asyncio.wait_for(asyncio.gather(*new_tasks), timeout=2)
    await asyncio.sleep(0)
    assert closed is True
    assert status.edits
    assert set(broadcast.broadcast_ids) == before_ids
    assert set(broadcast._background_tasks) == before_tasks


async def test_broadcast_drain_and_delete_user_resilience(monkeypatch):
    from pyrogram.errors import UserIsBlocked

    started = asyncio.Event()
    closed = False

    class BlockingCursor:
        def __init__(self):
            self.items = [{"id": 10}, {"id": 20}]
            self.index = 0

        def __aiter__(self):
            return self

        async def __anext__(self):
            if self.index == 1:
                started.set()
                await asyncio.Event().wait()
            if self.index >= len(self.items):
                raise StopAsyncIteration
            item = self.items[self.index]
            self.index += 1
            return item

        async def close(self):
            nonlocal closed
            closed = True

    class FakeMedia:
        async def copy(self, _user_id):
            raise UserIsBlocked()

    class FakeBroadcastMessage:
        reply_to_message = FakeMedia()

        async def reply_text(self, *_args, **_kwargs):
            return FakeStatus()

    class FakeStatus:
        async def delete(self):
            return None

    async def fake_count():
        return 2

    async def fake_cursor():
        return BlockingCursor()

    async def fake_auth(_uid):
        return False

    async def broken_delete(_uid):
        raise RuntimeError("db delete failed")

    monkeypatch.setattr(broadcast.db, "total_users_count", fake_count)
    monkeypatch.setattr(broadcast.db, "get_all_users", fake_cursor)
    monkeypatch.setattr(broadcast.db, "is_user_authorized", fake_auth)
    monkeypatch.setattr(broadcast.db, "delete_user", broken_delete)

    before_ids = set(broadcast.broadcast_ids)
    await broadcast.broadcast_message(as_client(FakeClient()), as_message(FakeBroadcastMessage()))
    await asyncio.wait_for(started.wait(), timeout=2)

    await broadcast.drain_broadcast_tasks()
    await asyncio.sleep(0)
    assert closed is True
    assert set(broadcast.broadcast_ids) == before_ids
    assert broadcast._background_tasks == set()


async def test_get_user_rejects_booleans():
    class SpyClient(FakeClient):
        def __init__(self):
            super().__init__()
            self.user_queries = []

        async def get_users(self, target):
            self.user_queries.append(target)
            return User(id=1, first_name="Ada")

    cli = SpyClient()
    assert await bot_utils.get_user(as_client(cli), True) is None
    assert await bot_utils.get_user(as_client(cli), False) is None
    assert cli.user_queries == []


async def test_get_user_resolves_targets_and_rejects_non_user_results():
    user = User(id=42, first_name="Ada")

    class SpyClient(FakeClient):
        def __init__(self, result):
            super().__init__()
            self.result = result
            self.user_queries = []

        async def get_users(self, target):
            self.user_queries.append(target)
            return self.result

    cli = SpyClient(user)
    assert await bot_utils.get_user(as_client(cli), "@ada") is user
    assert await bot_utils.get_user(as_client(cli), "42") is user
    assert await bot_utils.get_user(as_client(cli), 7) is user
    assert cli.user_queries == ["@ada", 42, 7]

    non_user_cli = SpyClient([user])
    assert await bot_utils.get_user(as_client(non_user_cli), 42) is None
    none_cli = SpyClient(None)
    assert await bot_utils.get_user(as_client(none_cli), 42) is None


async def test_require_token_uses_cached_client_me_without_get_me(monkeypatch):
    class CachedMeClient(FakeClient):
        def __init__(self):
            super().__init__()
            self.me = User(id=1, first_name="Bot", username="mybot")
            self.get_me_calls = 0

        async def get_me(self):
            self.get_me_calls += 1
            return self.me

    async def deny(_uid):
        return False

    async def fake_generate(_uid):
        return "tok123"

    async def passthrough(url):
        return url

    monkeypatch.setattr(Var, "TOKEN_ENABLED", True)
    monkeypatch.setattr(Var, "OWNER_ID", 999)
    monkeypatch.setattr(decorators, "allowed", deny)
    monkeypatch.setattr(decorators, "check", deny)
    monkeypatch.setattr(decorators, "generate", fake_generate)
    monkeypatch.setattr(decorators, "shorten", passthrough)

    cli = CachedMeClient()
    msg = FakeMessage(from_user=User(id=5, first_name="Ada"))
    assert await decorators.require_token(as_client(cli), as_message(msg)) is False
    assert cli.get_me_calls == 0
    assert len(msg.replies) == 1


async def test_broadcast_regular_shares_authorized_ids_once(monkeypatch):
    distinct_calls = []
    seen_auth_ids = []

    class FakeAuthCol:
        async def distinct(self, field):
            distinct_calls.append(field)
            return [101, 202]

    async def fake_count(*, auth_ids=None):
        seen_auth_ids.append(("count", auth_ids))
        return 0

    async def fake_cursor(*, auth_ids=None):
        seen_auth_ids.append(("cursor", auth_ids))
        raise AssertionError("cursor must not open when total is 0")

    class FakeStatus:
        def __init__(self):
            self.edits = []

        async def edit_text(self, text):
            self.edits.append(text)

    status = FakeStatus()

    class FakeBroadcastMessage:
        reply_to_message = object()

        async def reply_text(self, *_args, **_kwargs):
            return status

    monkeypatch.setattr(broadcast.db, "authorized_users_col", FakeAuthCol())
    monkeypatch.setattr(broadcast.db, "get_regular_users_count", fake_count)
    monkeypatch.setattr(broadcast.db, "get_regular_users_cursor", fake_cursor)

    await broadcast.broadcast_message(as_client(FakeClient()), as_message(FakeBroadcastMessage()), mode="regular")
    assert distinct_calls == ["user_id"]
    assert seen_auth_ids == [("count", [101, 202])]
    assert status.edits


def test_shared_media_fallback_extensions_and_mime_types():
    from types import SimpleNamespace

    from Thunder.utils.custom_dl import ByteStreamer
    from Thunder.utils.file_properties import get_fname, get_mime_type

    class VideoNote:
        file_id = None

    msg = SimpleNamespace(
        id=99,
        audio=None,
        document=None,
        photo=None,
        sticker=None,
        animation=None,
        video=None,
        voice=None,
        video_note=VideoNote(),
    )
    assert get_mime_type(as_message(msg)) == "video/mp4"
    assert get_fname(as_message(msg)).endswith(".mp4")

    streamer = ByteStreamer(as_client(FakeClient()))
    info = streamer.get_file_info_sync(as_message(msg))
    assert info["mime_type"] == "video/mp4"
    assert info["file_name"] == "Thunder_99.mp4"


async def test_canonical_drain_flushes_pending_touches_and_continues_on_error(monkeypatch):
    from Thunder.utils import canonical_files

    touched = []

    async def fake_touch(public_hash, *, reused=False):
        touched.append((public_hash, reused))
        if public_hash == "bad":
            raise RuntimeError("db touch error")

    monkeypatch.setattr(canonical_files.db, "touch_file_record", fake_touch)
    canonical_files._pending_touches.clear()

    canonical_files.schedule_touch_file_record({"public_hash": "bad"}, reused=False)
    canonical_files.schedule_touch_file_record({"public_hash": "good"}, reused=True)
    await canonical_files.drain_background_touch_tasks()

    assert touched == [("bad", False), ("good", True)]
    assert canonical_files._pending_touches == {}
    assert canonical_files._flush_task is None


async def test_fetch_canonical_message_uses_raw_invoke_zero_sleep_and_retries_flood(monkeypatch):
    from pyrogram import raw

    from Thunder.utils import canonical_files, flood_wait

    sleeps = []

    async def fake_sleep(delay):
        sleeps.append(delay)

    class RawChannelClient:
        me = None
        is_bot = True
        message_cache = {}

        def __init__(self):
            self.invoke_calls = []

        async def resolve_peer(self, _chat_id):
            return raw.types.InputPeerChannel(channel_id=1963752582, access_hash=1)

        async def invoke(self, rpc, sleep_threshold=None):
            self.invoke_calls.append((rpc, sleep_threshold))
            if len(self.invoke_calls) == 1:
                raise FloodPremiumWait(value=3)
            return raw.types.messages.ChannelMessages(
                pts=1,
                count=1,
                messages=[
                    raw.types.Message(
                        id=77,
                        date=1700000000,
                        peer_id=raw.types.PeerChannel(channel_id=1963752582),
                        message="",
                        entities=[],
                        restriction_reason=[],
                        media=raw.types.MessageMediaDocument(
                            document=raw.types.Document(
                                id=1,
                                access_hash=2,
                                file_reference=b"ref",
                                date=1700000000,
                                mime_type="application/octet-stream",
                                size=10,
                                dc_id=2,
                                attributes=[],
                            )
                        ),
                    )
                ],
                chats=[
                    raw.types.Channel(
                        id=1963752582,
                        title="BIN",
                        photo=raw.types.ChatPhotoEmpty(),
                        date=1700000000,
                        usernames=[],
                        restriction_reason=[],
                    )
                ],
                topics=[],
                users=[],
            )

    client = RawChannelClient()
    monkeypatch.setattr(canonical_files, "StreamBot", client)
    monkeypatch.setattr(flood_wait.asyncio, "sleep", fake_sleep)

    msg = await canonical_files._fetch_canonical_message({"canonical_message_id": 77})

    assert msg is not None
    assert msg.id == 77
    assert sleeps == [3]
    assert len(client.invoke_calls) == 2
    assert all(isinstance(rpc, raw.functions.channels.GetMessages) and threshold == 0
               for rpc, threshold in client.invoke_calls)


async def test_throttled_canonical_validation_preserves_existing_record(monkeypatch):
    """Regression: exhausted FloodWaits on GetMessages must not treat a valid record as stale."""
    from types import SimpleNamespace

    from pyrogram import raw

    from Thunder.utils import canonical_files, flood_wait

    existing = {
        "file_unique_id": "uid-1",
        "public_hash": "0" * 20,
        "canonical_message_id": 77,
        "file_name": "video.mp4",
        "mime_type": "video/mp4",
        "file_size": 1234,
        "seen_count": 1,
        "reuse_count": 0,
    }
    replaced = []
    copied = []

    class FloodOnlyClient:
        me = None
        is_bot = True
        message_cache = {}

        async def resolve_peer(self, _chat_id):
            return raw.types.InputPeerChannel(channel_id=1963752582, access_hash=1)

        async def invoke(self, _rpc, sleep_threshold=None):
            raise FloodWait(value=1)

    async def fake_sleep(_delay):
        pass

    async def fake_get_by_uid(_uid, **_kwargs):
        return existing

    async def fake_replace(record, *, expected_canonical_message_id=None):
        replaced.append(record)
        return True

    async def fake_copy(msg):
        copied.append(msg)
        return None

    async def unexpected_claim(*_args, **_kwargs):
        raise AssertionError("throttled validation must not acquire an ingest claim")

    canonical_files._cache_by_unique_id.clear()
    canonical_files._cache_by_hash.clear()
    canonical_files._cache_by_message_id.clear()
    canonical_files._remember(existing)
    monkeypatch.setattr(canonical_files, "StreamBot", FloodOnlyClient())
    monkeypatch.setattr(flood_wait.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(canonical_files.db, "get_file_by_unique_id", fake_get_by_uid)
    monkeypatch.setattr(canonical_files.db, "replace_file_record", fake_replace)
    monkeypatch.setattr(canonical_files.db, "acquire_file_ingest_claim", unexpected_claim)

    source_msg = SimpleNamespace(
        id=9,
        chat=SimpleNamespace(id=5),
        document=SimpleNamespace(file_unique_id="uid-1", file_size=1234, file_name="video.mp4"),
        audio=None,
        photo=None,
        sticker=None,
        animation=None,
        video=None,
        voice=None,
        video_note=None,
    )
    record, stored_msg, reused = await canonical_files.get_or_create_canonical_file(
        as_message(source_msg),
        fake_copy,
    )

    assert (record, stored_msg, reused) == (None, None, True)
    assert copied == []
    assert replaced == []
    assert canonical_files._cache_get(canonical_files._cache_by_hash, "0" * 20) == existing
    canonical_files._cache_by_unique_id.clear()
    canonical_files._cache_by_hash.clear()
    canonical_files._cache_by_message_id.clear()


async def test_a_canonical_validation_timeout_preserves_the_record(monkeypatch):
    """Regression: a deadline expiry must not force a duplicate BIN re-copy."""


    from Thunder.utils import canonical_files

    existing = {
        "file_unique_id": "uid-1",
        "public_hash": "0" * 20,
        "canonical_message_id": 77,
        "seen_count": 1,
        "reuse_count": 0,
    }
    copied = []

    class TimedOutClient:
        me = None
        is_bot = True
        message_cache = {}

        async def resolve_peer(self, _chat_id):
            await asyncio.sleep(10)

        async def invoke(self, _rpc, sleep_threshold=None):
            raise AssertionError("unreachable")

    async def fake_get_by_uid(_uid, **_kwargs):
        return existing

    async def fake_copy(msg):
        copied.append(msg)
        return None

    monkeypatch.setattr(canonical_files, "StreamBot", TimedOutClient())
    monkeypatch.setattr(canonical_files.Var, "OPERATION_SETUP_DEADLINE", 1)
    monkeypatch.setattr(canonical_files.db, "get_file_by_unique_id", fake_get_by_uid)

    canonical_files._cache_by_unique_id.clear()
    canonical_files._cache_by_hash.clear()
    canonical_files._cache_by_message_id.clear()
    canonical_files._remember(existing)

    record, stored_msg, reused = await canonical_files._get_reusable_canonical_record("uid-1")

    assert (record, stored_msg, reused) == (None, None, True)
    assert copied == []
    assert canonical_files._cache_get(canonical_files._cache_by_hash, "0" * 20) == existing
    canonical_files._cache_by_unique_id.clear()
    canonical_files._cache_by_hash.clear()
    canonical_files._cache_by_message_id.clear()


async def test_confirmed_stale_canonical_record_still_replaces_record(monkeypatch):
    from types import SimpleNamespace

    from pyrogram import raw

    from Thunder.utils import canonical_files

    existing = {
        "file_unique_id": "uid-1",
        "public_hash": "0" * 20,
        "canonical_message_id": 77,
        "file_name": "video.mp4",
        "mime_type": "video/mp4",
        "file_size": 1234,
        "seen_count": 1,
        "reuse_count": 0,
    }
    replaced = []
    released = []

    class EmptyMessageClient:
        me = None
        is_bot = True
        message_cache = {}

        async def resolve_peer(self, _chat_id):
            return raw.types.InputPeerChannel(channel_id=1963752582, access_hash=1)

        async def invoke(self, _rpc, sleep_threshold=None):
            return raw.types.messages.ChannelMessages(
                pts=1,
                count=1,
                messages=[raw.types.MessageEmpty(id=77)],
                chats=[],
                topics=[],
                users=[],
            )

    async def fake_get_by_uid(_uid, **_kwargs):
        return existing

    async def fake_claim(_uid, ttl_seconds=None):
        return True, "token"

    async def fake_release(uid, owner_token=None):
        released.append((uid, owner_token))

    async def fake_replace(record, *, expected_canonical_message_id=None):
        replaced.append(record)
        return True

    new_stored = SimpleNamespace(
        id=88,
        document=SimpleNamespace(file_unique_id="uid-1", file_size=1234, file_name="video.mp4", mime_type="video/mp4"),
        audio=None,
        photo=None,
        sticker=None,
        animation=None,
        video=None,
        voice=None,
        video_note=None,
    )

    async def fake_copy(_msg):
        return as_message(new_stored)

    canonical_files._cache_by_unique_id.clear()
    canonical_files._cache_by_hash.clear()
    canonical_files._cache_by_message_id.clear()
    canonical_files._remember(existing)
    monkeypatch.setattr(canonical_files, "StreamBot", EmptyMessageClient())
    monkeypatch.setattr(canonical_files.db, "get_file_by_unique_id", fake_get_by_uid)
    monkeypatch.setattr(canonical_files.db, "acquire_file_ingest_claim", fake_claim)
    _install_claim_renewal(monkeypatch, canonical_files)
    monkeypatch.setattr(canonical_files.db, "release_file_ingest_claim", fake_release)
    monkeypatch.setattr(canonical_files.db, "replace_file_record", fake_replace)

    source_msg = SimpleNamespace(
        id=9,
        chat=SimpleNamespace(id=5),
        document=SimpleNamespace(file_unique_id="uid-1", file_size=1234, file_name="video.mp4"),
        audio=None,
        photo=None,
        sticker=None,
        animation=None,
        video=None,
        voice=None,
        video_note=None,
    )
    record, stored_msg, reused = await canonical_files.get_or_create_canonical_file(
        as_message(source_msg),
        fake_copy,
    )

    assert record is not None
    assert record["canonical_message_id"] == 88
    assert stored_msg is as_message(new_stored)
    assert reused is False
    assert len(replaced) == 1
    assert released == [("uid-1", "token")]
    assert canonical_files._cache_get(canonical_files._cache_by_message_id, 77) is None
    assert canonical_files._cache_get(canonical_files._cache_by_message_id, 88) is record
    assert canonical_files._cache_get(canonical_files._cache_by_hash, record["public_hash"]) is record
    canonical_files._cache_by_unique_id.clear()
    canonical_files._cache_by_hash.clear()
    canonical_files._cache_by_message_id.clear()


@pytest.mark.parametrize("outcome", ["timeout", "unmatched"], ids=["timed-out", "lost-race"])
async def test_a_failed_stale_replacement_keeps_the_new_bin_copy(monkeypatch, outcome):
    """Regression: a failed replace must not delete the only valid BIN copy."""
    from types import SimpleNamespace

    from pymongo.errors import ExecutionTimeout
    from pyrogram import raw

    from Thunder.utils import canonical_files

    stale = {
        "file_unique_id": "uid-1",
        "public_hash": "0" * 20,
        "canonical_message_id": 77,
        "file_name": "video.mp4",
        "mime_type": "video/mp4",
        "file_size": 1234,
        "seen_count": 1,
        "reuse_count": 0,
    }
    released = []
    touched = []
    replaced_with = []

    class EmptyMessageClient:
        me = None
        is_bot = True
        message_cache = {}

        async def resolve_peer(self, _chat_id):
            return raw.types.InputPeerChannel(channel_id=1963752582, access_hash=1)

        async def invoke(self, _rpc, sleep_threshold=None):
            return raw.types.messages.ChannelMessages(
                pts=1, count=1, messages=[raw.types.MessageEmpty(id=77)],
                chats=[], topics=[], users=[])

    current: dict[str, dict | None] = {"record": stale}

    async def fake_get_by_uid(_uid, **_kwargs):
        return current["record"]

    async def fake_claim(_uid, ttl_seconds=None):
        return True, "token"

    async def fake_release(uid, owner_token=None):
        released.append((uid, owner_token))

    async def fake_replace(_record, *, expected_canonical_message_id=None):
        replaced_with.append(expected_canonical_message_id)
        if outcome == "timeout":
            raise ExecutionTimeout("write timed out", 50)
        current["record"] = None
        return False

    def fake_schedule(record, *, reused=False):
        touched.append((record, reused))

    new_stored = SimpleNamespace(
        id=88,
        document=SimpleNamespace(file_unique_id="uid-1", file_size=1234, file_name="video.mp4", mime_type="video/mp4"),
        audio=None, photo=None, sticker=None, animation=None, video=None, voice=None, video_note=None,
    )

    async def fake_copy(_msg):
        return as_message(new_stored)

    canonical_files._cache_by_unique_id.clear()
    canonical_files._cache_by_hash.clear()
    canonical_files._cache_by_message_id.clear()
    canonical_files._remember(stale)
    monkeypatch.setattr(canonical_files, "StreamBot", EmptyMessageClient())
    monkeypatch.setattr(canonical_files.db, "get_file_by_unique_id", fake_get_by_uid)
    monkeypatch.setattr(canonical_files.db, "acquire_file_ingest_claim", fake_claim)
    _install_claim_renewal(monkeypatch, canonical_files)
    monkeypatch.setattr(canonical_files.db, "release_file_ingest_claim", fake_release)
    monkeypatch.setattr(canonical_files.db, "replace_file_record", fake_replace)
    monkeypatch.setattr(canonical_files, "schedule_touch_file_record", fake_schedule)

    source_msg = SimpleNamespace(
        id=9,
        chat=SimpleNamespace(id=5),
        document=SimpleNamespace(file_unique_id="uid-1", file_size=1234, file_name="video.mp4"),
        audio=None, photo=None, sticker=None, animation=None, video=None, voice=None, video_note=None,
    )
    record, stored_msg, reused = await canonical_files.get_or_create_canonical_file(
        as_message(source_msg), fake_copy)

    assert record is None, "the stale record was not replaced"
    assert stored_msg is as_message(new_stored), "the new copy must stay usable"
    assert reused is False
    assert touched == [], "the dead record must not be re-cached as reusable"
    assert replaced_with == [77], "the replacement is conditional on the record it replaces"
    assert released == [("uid-1", "token")]
    canonical_files._cache_by_unique_id.clear()
    canonical_files._cache_by_hash.clear()
    canonical_files._cache_by_message_id.clear()


async def test_failed_canonical_lookup_is_not_cached(monkeypatch):
    from pymongo.errors import PyMongoError

    from Thunder.utils import canonical_files

    async def boom(public_hash):
        raise PyMongoError("db down")

    canonical_files._cache_by_hash.clear()
    monkeypatch.setattr(canonical_files.db, "get_file_by_hash", boom)
    with pytest.raises(PyMongoError):
        await canonical_files.get_file_by_hash("a" * 20)
    assert canonical_files._cache_by_hash == {}


def _clear_canonical_caches(canonical_files) -> None:
    canonical_files._cache_by_unique_id.clear()
    canonical_files._cache_by_hash.clear()
    canonical_files._cache_by_message_id.clear()


def _install_claim_renewal(monkeypatch, canonical_files, *, result=True):
    async def fake_renew(*_args, **_kwargs):
        return result

    monkeypatch.setattr(canonical_files.db, "renew_file_ingest_claim", fake_renew)


def _ingest_source():
    from types import SimpleNamespace

    return SimpleNamespace(
        id=9,
        chat=SimpleNamespace(id=5),
        document=SimpleNamespace(file_unique_id="uid-1", file_size=1234, file_name="video.mp4"),
        audio=None,
        photo=None,
        sticker=None,
        animation=None,
        video=None,
        voice=None,
        video_note=None,
    )


def _ingest_stored(message_id: int):
    from types import SimpleNamespace

    return SimpleNamespace(
        id=message_id,
        document=SimpleNamespace(
            file_unique_id="uid-1", file_size=1234, file_name="video.mp4", mime_type="video/mp4"),
        audio=None,
        photo=None,
        sticker=None,
        animation=None,
        video=None,
        voice=None,
        video_note=None,
    )


async def test_a_lost_claim_with_a_failed_competing_lookup_keeps_the_copy(monkeypatch):
    """A lookup failure must not cost an already-uploaded BIN copy."""
    from Thunder.utils import canonical_files

    stored = as_message(_ingest_stored(88))

    async def fake_reusable(_uid):
        return None, None, False

    async def fake_claim(_uid, *, ttl_seconds):
        return True, "token"

    renewals = []

    async def fake_renew(*_args, **_kwargs):
        renewals.append(1)
        return len(renewals) == 1

    async def fake_copy(_msg):
        return stored

    async def broken_competing(_uid):
        raise RuntimeError("lookup down")

    async def fake_release(*_args):
        return True

    _clear_canonical_caches(canonical_files)
    monkeypatch.setattr(canonical_files, "_get_reusable_canonical_record", fake_reusable)
    monkeypatch.setattr(canonical_files.db, "acquire_file_ingest_claim", fake_claim)
    monkeypatch.setattr(canonical_files.db, "renew_file_ingest_claim", fake_renew)
    monkeypatch.setattr(canonical_files.db, "release_file_ingest_claim", fake_release)
    monkeypatch.setattr(canonical_files, "_wait_for_other_worker_canonical_record", broken_competing)

    record, stored_msg, reused = await canonical_files.get_or_create_canonical_file(
        as_message(_ingest_source()), fake_copy)

    assert record is None
    assert stored_msg is stored
    assert reused is False
    _clear_canonical_caches(canonical_files)


async def test_ingest_claim_is_renewed_during_a_long_copy(monkeypatch):
    from Thunder.utils import canonical_files

    renewals = []
    created = []
    released = []
    stored = as_message(_ingest_stored(88))

    async def fake_reusable(_uid):
        return None, None, False

    async def fake_claim(_uid, *, ttl_seconds):
        return True, "token"

    async def fake_renew(_uid, token, *, ttl_seconds):
        renewals.append((token, ttl_seconds))
        return True

    async def fake_release(uid, token):
        released.append((uid, token))

    async def fake_copy(_msg):
        await asyncio.sleep(0.75)
        return stored

    async def fake_create(record):
        created.append(record)

    _clear_canonical_caches(canonical_files)
    monkeypatch.setattr(canonical_files, "_INGEST_CLAIM_TTL_SECONDS", 1)
    monkeypatch.setattr(canonical_files, "_get_reusable_canonical_record", fake_reusable)
    monkeypatch.setattr(canonical_files.db, "acquire_file_ingest_claim", fake_claim)
    monkeypatch.setattr(canonical_files.db, "renew_file_ingest_claim", fake_renew)
    monkeypatch.setattr(canonical_files.db, "release_file_ingest_claim", fake_release)
    monkeypatch.setattr(canonical_files.db, "create_file_record", fake_create)

    record, stored_message, reused = await canonical_files.get_or_create_canonical_file(
        as_message(_ingest_source()), fake_copy)

    assert record is not None
    assert stored_message is stored
    assert reused is False
    assert len(renewals) >= 3, "the 1 s lease must be renewed while the 750 ms copy is active"
    assert created == [record]
    assert released == [("uid-1", "token")]
    _clear_canonical_caches(canonical_files)


async def test_ambiguous_canonical_write_keeps_the_committed_copy(monkeypatch):
    """Regression: a CSOT expiry after commit must not delete the canonical BIN copy."""
    from pymongo.errors import ExecutionTimeout

    from Thunder.utils import canonical_files

    committed: dict = {}
    released = []
    touched = []

    async def fake_get_by_uid(_uid, **_kwargs):
        return committed.get("record")

    async def fake_claim(_uid, ttl_seconds=None):
        return True, "token"

    async def fake_release(uid, owner_token=None):
        released.append((uid, owner_token))

    async def fake_create(record):
        committed["record"] = record
        raise ExecutionTimeout("write timed out", 50)

    def fake_schedule(record, *, reused=False):
        touched.append((record, reused))

    stored = _ingest_stored(88)

    async def fake_copy(_msg):
        return as_message(stored)

    _clear_canonical_caches(canonical_files)
    monkeypatch.setattr(canonical_files.db, "get_file_by_unique_id", fake_get_by_uid)
    monkeypatch.setattr(canonical_files.db, "acquire_file_ingest_claim", fake_claim)
    _install_claim_renewal(monkeypatch, canonical_files)
    monkeypatch.setattr(canonical_files.db, "release_file_ingest_claim", fake_release)
    monkeypatch.setattr(canonical_files.db, "create_file_record", fake_create)
    monkeypatch.setattr(canonical_files, "schedule_touch_file_record", fake_schedule)

    record, stored_msg, reused = await canonical_files.get_or_create_canonical_file(
        as_message(_ingest_source()), fake_copy)

    assert record is committed["record"]
    assert record["canonical_message_id"] == 88
    assert stored_msg is None, "the stored copy is canonical and must not be deleted"
    assert reused is False
    assert touched == []
    assert released == [("uid-1", "token")]
    _clear_canonical_caches(canonical_files)


@pytest.mark.parametrize("other_is_live", [True, False], ids=["live", "stale"])
async def test_ambiguous_canonical_write_yields_only_to_a_live_record(monkeypatch, other_is_live):
    """When someone else's record won, return our copy for the caller to delete."""
    from pymongo.errors import ExecutionTimeout

    from Thunder.utils import canonical_files

    other = {
        "file_unique_id": "uid-1",
        "public_hash": "0" * 20,
        "canonical_message_id": 77,
        "seen_count": 1,
        "reuse_count": 0,
    }
    committed: dict = {}
    touched = []

    async def fake_get_by_uid(_uid, **_kwargs):
        return committed.get("record")

    async def fake_claim(_uid, ttl_seconds=None):
        return True, "token"

    async def fake_release(_uid, owner_token=None):
        return True

    async def fake_create(_record):
        committed["record"] = other
        raise ExecutionTimeout("write timed out", 50)

    async def fake_is_valid(_record, _uid):
        return other_is_live

    def fake_schedule(record, *, reused=False):
        touched.append((record, reused))

    stored = _ingest_stored(88)

    async def fake_copy(_msg):
        return as_message(stored)

    _clear_canonical_caches(canonical_files)
    monkeypatch.setattr(canonical_files.db, "get_file_by_unique_id", fake_get_by_uid)
    monkeypatch.setattr(canonical_files.db, "acquire_file_ingest_claim", fake_claim)
    _install_claim_renewal(monkeypatch, canonical_files)
    monkeypatch.setattr(canonical_files.db, "release_file_ingest_claim", fake_release)
    monkeypatch.setattr(canonical_files.db, "create_file_record", fake_create)
    monkeypatch.setattr(canonical_files, "schedule_touch_file_record", fake_schedule)
    monkeypatch.setattr(canonical_files, "_is_canonical_record_valid", fake_is_valid)

    record, stored_msg, reused = await canonical_files.get_or_create_canonical_file(
        as_message(_ingest_source()), fake_copy)

    if other_is_live:
        assert record is other
        assert stored_msg is as_message(stored), "an ambiguous insert keeps our copy"
        assert reused is False, "do not authorize deletion without a compare-and-swap"
        assert touched == [(other, False)]
    else:
        assert record is None
        assert stored_msg is as_message(stored), "a dead record must not displace our copy"
        assert reused is False
        assert touched == []
    _clear_canonical_caches(canonical_files)


async def test_a_cancelled_touch_drain_keeps_the_remaining_touches(monkeypatch):
    """Regression: shutdown cancellation must not start another flush past the deadline."""
    from Thunder.utils import canonical_files

    started = []
    entered = asyncio.Event()
    release = asyncio.Event()

    async def blocking_touch(public_hash, *, reused=False):
        started.append(public_hash)
        entered.set()
        await release.wait()

    monkeypatch.setattr(canonical_files.db, "touch_file_record", blocking_touch)
    monkeypatch.setattr(canonical_files, "_FLUSH_DELAY_SECONDS", 0)
    canonical_files._pending_touches.clear()
    for name in ("hash-1", "hash-2", "hash-3"):
        canonical_files._pending_touches[name] = ({}, False)
    flush_task = asyncio.create_task(canonical_files._flush_pending_touches())
    canonical_files._flush_task = flush_task

    await asyncio.wait_for(entered.wait(), 1)

    with pytest.raises(TimeoutError):
        await asyncio.wait_for(canonical_files.drain_background_touch_tasks(), 0.5)

    assert started == ["hash-1", "hash-2"], "the third touch must stay queued"
    assert set(canonical_files._pending_touches) == {"hash-1", "hash-2", "hash-3"}, \
        "every interrupted touch stays accounted for"
    release.set()
    await asyncio.gather(flush_task, return_exceptions=True)
    canonical_files._pending_touches.clear()


async def test_a_failed_ban_lookup_refuses_the_request_and_tells_the_user(monkeypatch):
    """Regression: a ban-check failure must never let the request through."""
    from Thunder.utils import decorators
    from Thunder.utils.messages import MSG_ERROR_GENERIC

    async def boom(_user_id):
        raise RuntimeError("db down")

    class Msg:
        from_user = User(id=7, first_name="Ada")

        def __init__(self):
            self.replies = []

        async def reply_text(self, text, **_kwargs):
            self.replies.append(text)

    class Unreachable(Msg):
        async def reply_text(self, text, **_kwargs):
            raise RuntimeError("telegram down")

    msg = Msg()
    monkeypatch.setattr(decorators.db, "is_user_banned", boom)
    assert await decorators.check_banned(None, as_message(msg)) is False
    assert msg.replies == [MSG_ERROR_GENERIC]

    assert await decorators.check_banned(None, as_message(Unreachable())) is False

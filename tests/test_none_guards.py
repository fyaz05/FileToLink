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
    MSG_ERROR_ANONYMOUS_LINK,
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


@pytest.mark.parametrize(("chat_type", "replies"), [
    (ChatType.GROUP, [MSG_ERROR_ANONYMOUS_LINK]),
    (ChatType.SUPERGROUP, [MSG_ERROR_ANONYMOUS_LINK]),
    (ChatType.FORUM, [MSG_ERROR_ANONYMOUS_LINK]),
    (ChatType.CHANNEL, []),
])
async def test_a_senderless_link_request_is_refused(monkeypatch, chat_type, replies):
    """Regression: the rate limiter dropped these with only an error log."""
    processed = []

    async def fake_handle(*args, **_kwargs):
        processed.append(args)

    monkeypatch.setattr(stream, "handle_rate_limited_request", fake_handle)
    chat = Chat(id=-100123, type=chat_type)
    msg = FakeMessage(chat=chat, sender_chat=chat)
    await stream.link_handler(as_client(FakeClient()), as_message(msg))
    assert msg.replies == replies
    assert processed == []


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
    monkeypatch.setattr(stream, "get_uniqid", lambda _msg: "u1")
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
    monkeypatch.setattr(broadcast.db, "is_user_authorized_strict", fake_auth)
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

        async def invoke(self, rpc, sleep_threshold=None, **_kwargs):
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

        async def invoke(self, _rpc, sleep_threshold=None, **_kwargs):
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

        async def invoke(self, _rpc, sleep_threshold=None, **_kwargs):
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

        async def invoke(self, _rpc, sleep_threshold=None, **_kwargs):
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

        async def invoke(self, _rpc, sleep_threshold=None, **_kwargs):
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

    async def forbid_create(_record):
        pytest.fail("must not write canonical record after losing claim")

    _clear_canonical_caches(canonical_files)
    monkeypatch.setattr(canonical_files, "_get_reusable_canonical_record", fake_reusable)
    monkeypatch.setattr(canonical_files.db, "acquire_file_ingest_claim", fake_claim)
    monkeypatch.setattr(canonical_files.db, "renew_file_ingest_claim", fake_renew)
    monkeypatch.setattr(canonical_files.db, "release_file_ingest_claim", fake_release)
    monkeypatch.setattr(canonical_files.db, "create_file_record", forbid_create)
    monkeypatch.setattr(canonical_files, "_wait_for_other_worker_canonical_record", broken_competing)

    record, stored_msg, reused = await canonical_files.get_or_create_canonical_file(
        as_message(_ingest_source()), fake_copy)

    assert len(renewals) == 2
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
        canonical_files._pending_touches[name] = False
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


async def test_generated_links_use_new_d_and_w_routes(monkeypatch):
    from types import SimpleNamespace

    from Thunder.vars import Var

    monkeypatch.setattr(Var, "URL", "https://example.invalid/", raising=False)
    monkeypatch.setattr(Var, "SHORTEN_MEDIA_LINKS", False, raising=False)
    public_hash = "a" * 20
    canonical = await bot_utils.gen_canonical_links(
        file_name="My Movie (2026).mkv",
        file_size=1024,
        public_hash=public_hash,
        shortener=False,
    )
    assert canonical["online_link"] == f"https://example.invalid/d/{public_hash}/My-Movie-2026.mkv"
    assert canonical["stream_link"] == f"https://example.invalid/w/{public_hash}/My-Movie-2026.mkv"

    msg = SimpleNamespace(
        id=42,
        document=SimpleNamespace(file_name="Clip (HD).mp4", file_size=2048, file_unique_id="uniq123"),
        audio=None, photo=None, sticker=None, animation=None, video=None, voice=None, video_note=None,
    )
    fallback = await bot_utils.gen_links(as_message(msg), shortener=False)
    token = bot_utils.build_fallback_token(42, "uniq123")
    assert fallback["online_link"] == f"https://example.invalid/d/{token}/Clip-HD.mp4"
    assert fallback["stream_link"] == f"https://example.invalid/w/{token}/Clip-HD.mp4"


async def test_gen_links_rejects_message_without_file_unique_id():
    from types import SimpleNamespace

    msg = SimpleNamespace(
        id=42,
        document=SimpleNamespace(file_name="Clip.mp4", file_size=2048, file_unique_id=None),
        audio=None, photo=None, sticker=None, animation=None, video=None, voice=None, video_note=None,
    )
    with pytest.raises(ValueError, match="file_unique_id"):
        await bot_utils.gen_links(as_message(msg), shortener=False)


def test_default_media_name_handles_video_mpeg_and_deterministic_fallback():
    from Thunder.utils.file_properties import default_media_name
    from Thunder.utils.render_template import classify_media

    video_mpeg = default_media_name(None, "video/mpeg", "uid123456")
    assert video_mpeg == "file_uid12345.mpg"
    assert classify_media(video_mpeg, "video/mpeg") == "video"
    assert default_media_name(None, "audio/mpeg", "uid123456") == "file_uid12345.mp3"
    audio_mp4 = default_media_name(None, "audio/mp4; codecs=mp4a.40.2", "uid123456")
    assert audio_mp4 == "file_uid12345.m4a"
    assert classify_media(audio_mp4, "audio/mp4") == "audio"
    video_mkv = default_media_name(None, "video/x-matroska", "uid123456")
    assert video_mkv == "file_uid12345.mkv"
    assert classify_media(video_mkv, "video/x-matroska") == "video"
    audio_mka = default_media_name(None, "audio/x-matroska", "uid123456")
    assert audio_mka == "file_uid12345.mka"
    assert classify_media(audio_mka, "audio/x-matroska") == "audio"
    svg = default_media_name(None, "image/svg+xml", "uid123456")
    assert svg == "file_uid12345.svg"
    assert classify_media(svg, "image/svg+xml") == "other"
    assert default_media_name(None, "video/mp4\r\nX-Evil: 1", "uid123456") == "file_uid12345.bin"
    assert classify_media("file_uid12345.bin", "video/mp4\r\nX-Evil: 1") == "other"
    assert default_media_name(None, "vid\r\neo/mp4", "uid123456") == "file_uid12345.bin"
    assert default_media_name(None, "video/foo/bar", "uid123456") == "file_uid12345.bin"
    assert classify_media("file_uid12345.bin", "video/foo/bar") == "other"
    assert default_media_name(None, "text/plain", "uid123456") == "file_uid12345.txt"
    assert default_media_name("   ", "video/mp4", "uid123456") == "file_uid12345.mp4"
    assert default_media_name(None, "image/jpeg", "uid123456") == "file_uid12345.jpg"
    assert default_media_name(None, "application/pdf", "uid123456", fallback_ext="bin") == "file_uid12345.pdf"
    assert (
        default_media_name(None, "application/octet-stream", "uid123456", fallback_ext="webp")
        == "file_uid12345.webp"
    )
    assert default_media_name(None, "video/mp4", None, message_id=99) == "Thunder_99.mp4"


async def test_process_single_skips_gen_links_when_stored_msg_lacks_unique_id(monkeypatch):
    from Thunder.utils.messages import MSG_ERROR_PROCESSING_MEDIA

    gen_calls = []

    async def no_canonical(_file_msg, _forward):
        return None, FakeMessage(), False

    async def unexpected_gen(*_args, **_kwargs):
        gen_calls.append(True)
        return {"online_link": "x", "stream_link": "y", "media_name": "n", "media_size": "1 B"}

    monkeypatch.setattr(stream, "get_or_create_canonical_file", no_canonical)
    monkeypatch.setattr(stream, "gen_links", unexpected_gen)

    status = FakeStatus()
    msg = FakeMessage(chat=Chat(id=50, type=ChatType.PRIVATE), from_user=User(id=5, first_name="Ada"))
    result = await stream.process_single(
        as_client(FakeClient()), as_message(msg), as_message(FakeMessage()), as_message(status), False
    )
    assert result is None
    assert gen_calls == []
    assert status.edits == [MSG_ERROR_PROCESSING_MEDIA]
    assert status.deleted is False


@pytest.mark.parametrize("retry_fails", [False, True], ids=["retry-succeeds", "retry-fails"])
async def test_fwd_media_retries_media_caption_too_long_with_empty_caption(retry_fails):
    from pyrogram.errors import MediaCaptionTooLong

    copied = FakeMessage()
    calls = []

    class CaptionTooLongMsg(FakeMessage):
        async def copy(self, **kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                raise MediaCaptionTooLong
            if retry_fails:
                raise RuntimeError("copy failed")
            return copied

    result = await stream.fwd_media(as_message(CaptionTooLongMsg()))
    assert calls == [
        {"chat_id": Var.BIN_CHANNEL},
        {"chat_id": Var.BIN_CHANNEL, "caption": ""},
    ]
    assert result is (None if retry_fails else copied)


async def test_process_single_edits_status_on_throttled_canonical(monkeypatch):
    from Thunder.utils.messages import MSG_ERROR_PROCESSING_MEDIA

    fwd_calls = []

    async def throttled(_file_msg, _forward):
        return None, None, True

    async def unexpected_fwd(file_msg):
        fwd_calls.append(file_msg)
        return None

    monkeypatch.setattr(stream, "get_or_create_canonical_file", throttled)
    monkeypatch.setattr(stream, "fwd_media", unexpected_fwd)

    status = FakeStatus()
    msg = FakeMessage(chat=Chat(id=50, type=ChatType.PRIVATE), from_user=User(id=5, first_name="Ada"))
    result = await stream.process_single(
        as_client(FakeClient()), as_message(msg), as_message(FakeMessage()), as_message(status), False
    )
    assert result is None
    assert fwd_calls == []
    assert status.edits == [MSG_ERROR_PROCESSING_MEDIA]
    assert status.deleted is False


async def test_process_single_edits_status_on_failed_fwd_media(monkeypatch):
    from Thunder.utils.messages import MSG_ERROR_PROCESSING_MEDIA

    fwd_calls = []

    async def no_canonical(_file_msg, _forward):
        return None, None, False

    async def failed_fwd(file_msg):
        fwd_calls.append(file_msg)
        return None

    monkeypatch.setattr(stream, "get_or_create_canonical_file", no_canonical)
    monkeypatch.setattr(stream, "fwd_media", failed_fwd)

    status = FakeStatus()
    msg = FakeMessage(chat=Chat(id=50, type=ChatType.PRIVATE), from_user=User(id=5, first_name="Ada"))
    file_msg = FakeMessage()
    result = await stream.process_single(
        as_client(FakeClient()), as_message(msg), as_message(file_msg), as_message(status), False
    )
    assert result is None
    assert fwd_calls == [file_msg]
    assert status.edits == [MSG_ERROR_PROCESSING_MEDIA]
    assert status.deleted is False


async def test_process_single_skips_double_forward_when_uniqid_present(monkeypatch):
    from types import SimpleNamespace

    from Thunder.utils.messages import MSG_ERROR_PROCESSING_MEDIA

    fwd_calls = []

    async def no_canonical(_file_msg, _forward):
        return None, None, False

    async def unexpected_fwd(file_msg):
        fwd_calls.append(file_msg)
        return None

    monkeypatch.setattr(stream, "get_or_create_canonical_file", no_canonical)
    monkeypatch.setattr(stream, "fwd_media", unexpected_fwd)

    status = FakeStatus()
    msg = FakeMessage(chat=Chat(id=50, type=ChatType.PRIVATE), from_user=User(id=5, first_name="Ada"))
    file_msg = SimpleNamespace(
        id=11,
        document=SimpleNamespace(file_unique_id="uid-1"),
        audio=None,
        photo=None,
        sticker=None,
        animation=None,
        video=None,
        voice=None,
        video_note=None,
    )
    result = await stream.process_single(
        as_client(FakeClient()), as_message(msg), as_message(file_msg), as_message(status), False
    )
    assert result is None
    assert fwd_calls == []
    assert status.edits == [MSG_ERROR_PROCESSING_MEDIA]
    assert status.deleted is False


async def test_process_single_reports_exception_type_not_message(monkeypatch):
    from Thunder.utils.messages import MSG_ERROR_PROCESSING_MEDIA

    alerts = []

    async def boom(_file_msg, _forward):
        raise RuntimeError("secret-token-value")

    async def capture_alert(_cli, text):
        alerts.append(text)

    monkeypatch.setattr(stream, "get_or_create_canonical_file", boom)
    monkeypatch.setattr(stream, "notify_own", capture_alert)

    status = FakeStatus()
    msg = FakeMessage(chat=Chat(id=50, type=ChatType.PRIVATE), from_user=User(id=5, first_name="Ada"))
    result = await stream.process_single(
        as_client(FakeClient()), as_message(msg), as_message(FakeMessage()), as_message(status), False
    )
    assert result is None
    assert status.edits == [MSG_ERROR_PROCESSING_MEDIA]
    assert len(alerts) == 1
    assert "RuntimeError" in alerts[0]
    assert "secret-token-value" not in alerts[0]


async def test_process_batch_escapes_html_and_counts_missing_messages(monkeypatch):
    from pyrogram import enums
    from pyrogram.enums import MessageMediaType

    from Thunder.utils.messages import MSG_PROCESSING_RESULT

    class RecordingMsg(FakeMessage):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.reply_calls = []

        async def reply_text(self, text=None, **kwargs):
            self.reply_calls.append((text, kwargs))
            return self

    async def partial_fetch(_bot, _chat_id, _batch_ids, *, deadline=None):
        return [Message(id=1, media=MessageMediaType.DOCUMENT)]

    async def fake_single(*_args, **_kwargs):
        return {"online_link": "https://example.invalid/f?a=1&b=<2>"}

    monkeypatch.setattr(stream, "fetch_messages", partial_fetch)
    monkeypatch.setattr(stream, "process_single", fake_single)

    bot = FakeClient()
    status = FakeStatus()
    msg = RecordingMsg(
        chat=Chat(id=-10055, type=ChatType.SUPERGROUP, title="Team <A&B>"),
        from_user=User(id=5, first_name="Ada"),
    )
    await stream.process_batch(as_client(bot), as_message(msg), 1, 3, as_message(status), False)

    assert status.edits[-1] == MSG_PROCESSING_RESULT.format(processed=1, total=3, failed=2)
    assert len(msg.reply_calls) == 1
    reply_text, reply_kwargs = msg.reply_calls[0]
    assert reply_kwargs["parse_mode"] == enums.ParseMode.HTML
    assert "https://example.invalid/f?a=1&amp;b=&lt;2&gt;" in reply_text
    assert "<2>" not in reply_text

    assert len(bot.sent) == 1
    dm_text = bot.sent[0]["text"]
    assert bot.sent[0]["parse_mode"] == enums.ParseMode.HTML
    assert "Team &lt;A&amp;B&gt;" in dm_text
    assert "<A&B>" not in dm_text
    assert "https://example.invalid/f?a=1&amp;b=&lt;2&gt;" in dm_text


async def test_process_batch_splits_utf16_chunks_and_notifies_dm_failure_once(monkeypatch):
    from pyrogram.enums import MessageMediaType

    from Thunder.utils.messages import MSG_ERROR_DM_FAILED

    urls = iter([
        f"https://example.invalid/1/{'😀' * 1500}",
        f"https://example.invalid/2/{'😀' * 1500}",
    ])
    dm_attempts = []

    async def fetch_two(_bot, _chat_id, batch_ids, *, deadline=None):
        return [Message(id=mid, media=MessageMediaType.DOCUMENT) for mid in batch_ids]

    async def fake_single(*_args, **_kwargs):
        return {"online_link": next(urls)}

    async def no_sleep(_delay):
        pass

    class FailingDMClient(FakeClient):
        async def send_message(self, **kwargs):
            dm_attempts.append(kwargs)
            raise RuntimeError("dm blocked")

    monkeypatch.setattr(stream, "fetch_messages", fetch_two)
    monkeypatch.setattr(stream, "process_single", fake_single)
    monkeypatch.setattr(stream.asyncio, "sleep", no_sleep)

    msg = FakeMessage(
        chat=Chat(id=-10055, type=ChatType.SUPERGROUP, title="Group"),
        from_user=User(id=5, first_name="Ada"),
    )
    await stream.process_batch(
        as_client(FailingDMClient()), as_message(msg), 1, 2, as_message(FakeStatus()), False
    )

    assert len(dm_attempts) == 2
    assert len(msg.replies) == 3
    assert msg.replies.count(MSG_ERROR_DM_FAILED) == 1
    assert "https://example.invalid/1/" in msg.replies[0]
    assert "https://example.invalid/2/" not in msg.replies[0]
    assert msg.replies[1] == MSG_ERROR_DM_FAILED
    assert "https://example.invalid/2/" in msg.replies[2]


@pytest.mark.parametrize("reply_fails", [False, True], ids=["reply-ok", "reply-fails"])
@pytest.mark.parametrize("member_status", ["LEFT", "BANNED"])
async def test_force_channel_rejects_left_and_banned_and_catches_reply_failure(
    monkeypatch, member_status, reply_fails
):
    from types import SimpleNamespace

    from pyrogram.enums import ChatMemberStatus

    status_enum = ChatMemberStatus[member_status]

    class MemberClient(FakeClient):
        async def get_chat_member(self, chat_id, user_id):
            return SimpleNamespace(status=status_enum)

    class MaybeFailingMsg(FakeMessage):
        async def reply_text(self, text=None, **kwargs):
            if reply_fails:
                raise RuntimeError("cannot reply")
            return await super().reply_text(text, **kwargs)

    chat = Chat(id=-100123, type=ChatType.CHANNEL, title="ReqChan", invite_link="https://t.me/+req")
    monkeypatch.setattr(Var, "FORCE_CHANNEL_ID", -100123)
    monkeypatch.setattr(force_channel, "_force_link", None)
    monkeypatch.setattr(force_channel, "_force_title", None)

    msg = MaybeFailingMsg(from_user=User(id=5, first_name="Ada"))
    assert await force_channel.force_channel_check(as_client(MemberClient(chat)), as_message(msg)) is False
    if reply_fails:
        assert msg.replies == []
    else:
        assert len(msg.replies) == 1
        assert "ReqChan" in msg.replies[0]


async def test_force_channel_catches_error_reply_failure(monkeypatch):
    class BrokenMemberClient(FakeClient):
        async def get_chat_member(self, chat_id, user_id):
            raise RuntimeError("telegram error")

    class FailingMsg(FakeMessage):
        async def reply_text(self, text=None, **kwargs):
            raise RuntimeError("cannot reply")

    monkeypatch.setattr(Var, "FORCE_CHANNEL_ID", -100123)
    msg = FailingMsg(from_user=User(id=5, first_name="Ada"))
    assert await force_channel.force_channel_check(as_client(BrokenMemberClient()), as_message(msg)) is False


@pytest.mark.parametrize("mode", ["authorized", "regular", "all"])
async def test_broadcast_unreachable_auth_lookup_strategy(monkeypatch, mode):
    from pyrogram.errors import UserIsBlocked

    deleted = []
    strict_calls = []
    replies = []

    class ListCursor:
        def __init__(self, items):
            self._iter = iter(items)

        def __aiter__(self):
            return self

        async def __anext__(self):
            try:
                return next(self._iter)
            except StopIteration as exc:
                raise StopAsyncIteration from exc

    class FakeMedia:
        async def copy(self, _user_id):
            raise UserIsBlocked()

    class FakeBroadcastMessage:
        reply_to_message = FakeMedia()

        async def reply_text(self, text=None, **_kwargs):
            replies.append(text)
            return FakeStatus()

    class FakeAuthCol:
        async def distinct(self, _field):
            return [101]

    async def fake_count(*, auth_ids=None):
        return 2 if mode == "regular" else 1

    async def fake_cursor(*, auth_ids=None):
        return ListCursor([{"id": 101}, {"id": 202}] if mode == "regular" else [{"id": 202}])

    async def fake_strict(uid):
        strict_calls.append(uid)
        return uid == 101

    async def fake_delete(uid):
        deleted.append(uid)

    monkeypatch.setattr(broadcast.db, "authorized_users_col", FakeAuthCol())
    monkeypatch.setattr(broadcast.db, "get_authorized_users_count", fake_count)
    monkeypatch.setattr(broadcast.db, "get_authorized_users_cursor", fake_cursor)
    monkeypatch.setattr(broadcast.db, "get_regular_users_count", fake_count)
    monkeypatch.setattr(broadcast.db, "get_regular_users_cursor", fake_cursor)
    monkeypatch.setattr(broadcast.db, "total_users_count", fake_count)
    monkeypatch.setattr(broadcast.db, "get_all_users", fake_cursor)
    monkeypatch.setattr(broadcast.db, "is_user_authorized_strict", fake_strict)
    monkeypatch.setattr(broadcast.db, "delete_user", fake_delete)

    before_tasks = set(broadcast._background_tasks)
    await broadcast.broadcast_message(as_client(FakeClient()), as_message(FakeBroadcastMessage()), mode=mode)
    new_tasks = set(broadcast._background_tasks) - before_tasks
    await asyncio.wait_for(asyncio.gather(*new_tasks), timeout=2)

    if mode == "authorized":
        assert strict_calls == []
        assert deleted == []
        assert "**Failed Deliveries:** `1`" in replies[-1]
        assert "**Accounts Removed (Blocked/Deactivated):** `0`" in replies[-1]
    elif mode == "regular":
        assert strict_calls == [101, 202]
        assert deleted == [202]
        assert "**Failed Deliveries:** `1`" in replies[-1]
        assert "**Accounts Removed (Blocked/Deactivated):** `1`" in replies[-1]
    else:
        assert strict_calls == [202]
        assert deleted == [202]
        assert "**Failed Deliveries:** `0`" in replies[-1]
        assert "**Accounts Removed (Blocked/Deactivated):** `1`" in replies[-1]


async def test_broadcast_counts_and_logs_removal_only_after_delete_succeeds(monkeypatch):
    from pyrogram.errors import UserIsBlocked

    warnings = []
    replies = []

    class OneItemCursor:
        def __init__(self):
            self._done = False

        def __aiter__(self):
            return self

        async def __anext__(self):
            if self._done:
                raise StopAsyncIteration
            self._done = True
            return {"id": 202}

    class FakeMedia:
        async def copy(self, _user_id):
            raise UserIsBlocked()

    class FakeBroadcastMessage:
        reply_to_message = FakeMedia()

        async def reply_text(self, text=None, **_kwargs):
            replies.append(text)
            return FakeStatus()

    async def fake_count():
        return 1

    async def fake_cursor():
        return OneItemCursor()

    async def not_auth(_uid):
        return False

    async def broken_delete(_uid):
        raise RuntimeError("db delete failed")

    monkeypatch.setattr(broadcast.db, "total_users_count", fake_count)
    monkeypatch.setattr(broadcast.db, "get_all_users", fake_cursor)
    monkeypatch.setattr(broadcast.db, "is_user_authorized_strict", not_auth)
    monkeypatch.setattr(broadcast.db, "delete_user", broken_delete)
    monkeypatch.setattr(broadcast.logger, "warning", lambda msg, *a, **kw: warnings.append(msg))

    before_tasks = set(broadcast._background_tasks)
    await broadcast.broadcast_message(as_client(FakeClient()), as_message(FakeBroadcastMessage()))
    new_tasks = set(broadcast._background_tasks) - before_tasks
    await asyncio.wait_for(asyncio.gather(*new_tasks), timeout=2)

    assert not any("removed due to" in w for w in warnings)
    assert "**Failed Deliveries:** `1`" in replies[-1]
    assert "**Accounts Removed (Blocked/Deactivated):** `0`" in replies[-1]


async def test_broadcast_cleans_up_id_on_base_exception(monkeypatch):
    async def cancelled_count():
        raise asyncio.CancelledError

    monkeypatch.setattr(broadcast.db, "total_users_count", cancelled_count)
    before_ids = set(broadcast.broadcast_ids)
    msg = FakeMessage(reply_to_message=object())
    with pytest.raises(asyncio.CancelledError):
        await broadcast.broadcast_message(as_client(FakeClient()), as_message(msg))
    assert set(broadcast.broadcast_ids) == before_ids


@pytest.mark.parametrize("outcome", ["activated", "already-used", "expired"])
async def test_start_token_uses_atomic_find_one_and_update(monkeypatch, outcome):
    from datetime import datetime

    from Thunder.utils.messages import MSG_TOKEN_ACTIVATED

    await allow(monkeypatch)

    class FakeTokenCol:
        def __init__(self):
            self.atomic_calls = []
            self.find_calls = []

        async def find_one_and_update(self, query, update):
            self.atomic_calls.append((query, update))
            return {"token": "tok", "user_id": 7} if outcome == "activated" else None

        async def find_one(self, query):
            self.find_calls.append(query)
            if outcome == "already-used":
                return {"token": "tok", "user_id": 7, "activated": True}
            return {"token": "tok", "user_id": 7, "activated": False}

    class FakeDB:
        def __init__(self, token_col):
            self.token_col = token_col

    token_col = FakeTokenCol()
    monkeypatch.setattr(common, "db", FakeDB(token_col))

    async def no_log(*_args):
        pass

    monkeypatch.setattr(common, "log_newusr", no_log)
    msg = FakeMessage(command=["start", "tok"], from_user=User(id=7, first_name="Ada"))
    await common.start_command(as_client(object()), as_message(msg))

    assert len(token_col.atomic_calls) == 1
    query, update = token_col.atomic_calls[0]
    assert query["token"] == "tok"
    assert query["user_id"] == 7
    assert query["activated"] is False
    assert isinstance(query["expires_at"]["$gt"], datetime)
    assert query["expires_at"]["$gt"].tzinfo is None
    assert update["$set"]["activated"] is True

    if outcome == "activated":
        assert token_col.find_calls == []
        assert msg.replies == [MSG_TOKEN_ACTIVATED.format(duration_hours=round(float(Var.TOKEN_TTL_HOURS), 1))]
    elif outcome == "already-used":
        assert token_col.find_calls == [{"token": "tok"}]
        assert "already been activated" in msg.replies[0]
    else:
        assert token_col.find_calls == [{"token": "tok"}]
        assert "expired" in msg.replies[0].lower()
        assert "button below" not in msg.replies[0].lower()


async def test_start_token_without_user_id_field_is_rejected(monkeypatch):
    await allow(monkeypatch)

    class FakeTokenCol:
        async def find_one_and_update(self, _query, _update):
            return None

        async def find_one(self, _query):
            return {"token": "tok"}

    class FakeDB:
        def __init__(self, token_col):
            self.token_col = token_col

    async def no_log(*_args):
        pass

    monkeypatch.setattr(common, "db", FakeDB(FakeTokenCol()))
    monkeypatch.setattr(common, "log_newusr", no_log)
    msg = FakeMessage(command=["start", "tok"], from_user=User(id=7, first_name="Ada"))
    await common.start_command(as_client(object()), as_message(msg))
    assert len(msg.replies) == 1
    assert "not for your account" in msg.replies[0]


async def test_safe_edit_message_handles_not_modified_forbidden_and_error():
    from pyrogram.errors import MessageDeleteForbidden, MessageNotModified

    class EditMsg:
        id = 7

        def __init__(self, exc):
            self.exc = exc

        async def edit_text(self, _text, **_kwargs):
            raise self.exc

    not_mod = EditMsg(MessageNotModified())
    assert await bot_utils.safe_edit_message(as_message(not_mod), "hi") is not_mod
    assert await bot_utils.safe_edit_message(as_message(EditMsg(MessageDeleteForbidden())), "hi") is None
    assert await bot_utils.safe_edit_message(as_message(EditMsg(RuntimeError("boom"))), "hi") is None


async def test_log_newusr_handles_db_error_existing_user_and_telegram_error(monkeypatch):
    monkeypatch.setattr(Var, "BIN_CHANNEL", -100999)

    class ErrorDB:
        async def add_user(self, _uid):
            raise RuntimeError("db down")

    class ExistingDB:
        async def add_user(self, _uid):
            return False

    class NewDB:
        async def add_user(self, _uid):
            return True

    class FailingSendClient(FakeClient):
        async def send_message(self, **kwargs):
            raise RuntimeError("telegram down")

    cli = FakeClient()
    monkeypatch.setattr(bot_utils, "db", ErrorDB())
    await bot_utils.log_newusr(as_client(cli), 1, "Ada")
    assert cli.sent == []

    monkeypatch.setattr(bot_utils, "db", ExistingDB())
    await bot_utils.log_newusr(as_client(cli), 2, "Ada")
    assert cli.sent == []

    monkeypatch.setattr(bot_utils, "db", NewDB())
    await bot_utils.log_newusr(as_client(FailingSendClient()), 3, "Ada")


async def test_get_user_invalid_inputs_return_none():
    class SpyClient(FakeClient):
        def __init__(self):
            super().__init__()
            self.calls = []

        async def get_users(self, target):
            self.calls.append(target)
            return None

    cli = SpyClient()
    for bad in ("abc", "-1", "", None):
        assert await bot_utils.get_user(as_client(cli), bad) is None
    assert cli.calls == []


async def test_notify_own_sends_to_owners_and_bin_channel_ignoring_failures(monkeypatch):
    class PartialClient(FakeClient):
        async def send_message(self, **kwargs):
            self.sent.append(kwargs["chat_id"])
            if kwargs["chat_id"] == 1:
                raise RuntimeError("blocked")

    cli = PartialClient()
    monkeypatch.setattr(Var, "OWNER_ID", [1, 2])
    monkeypatch.setattr(Var, "BIN_CHANNEL", -100999)
    await bot_utils.notify_own(as_client(cli), "alert")
    assert set(cli.sent) == {1, 2, -100999}


async def test_channel_receive_handler_skips_double_forward_when_uniqid_present(monkeypatch):
    from types import SimpleNamespace

    class FakeChannelDB:
        async def is_channel_banned(self, _chat_id):
            return None

    async def always_admin(_cli, _chat_id):
        return True

    async def no_shortener(_cli, _msg):
        return False

    fwd_calls = []

    async def no_canonical(_msg, _fwd):
        return None, None, False

    async def unexpected_fwd(m):
        fwd_calls.append(m)
        return None

    async def run_now(bot, message, handler, *args, **kwargs):
        await handler(bot, message, *args, **kwargs)

    monkeypatch.setattr(Var, "CHANNEL", True)
    monkeypatch.setattr(Var, "BANNED_CHANNELS", set())
    monkeypatch.setattr(stream, "db", FakeChannelDB())
    monkeypatch.setattr(stream, "is_admin", always_admin)
    monkeypatch.setattr(stream, "get_shortener_status", no_shortener)
    monkeypatch.setattr(stream, "get_or_create_canonical_file", no_canonical)
    monkeypatch.setattr(stream, "fwd_media", unexpected_fwd)
    monkeypatch.setattr(stream, "handle_rate_limited_request", run_now)

    msg = SimpleNamespace(
        id=15,
        chat=Chat(id=-10055, type=ChatType.CHANNEL, title="Chan"),
        sender_chat=SimpleNamespace(id=-10055),
        from_user=None,
        document=SimpleNamespace(file_unique_id="uid-ch"),
        audio=None,
        photo=None,
        sticker=None,
        animation=None,
        video=None,
        voice=None,
        video_note=None,
    )
    await stream.channel_receive_handler(as_client(FakeClient()), as_message(msg))
    assert fwd_calls == []


async def test_channel_receive_handler_skips_gen_links_when_stored_msg_lacks_unique_id(monkeypatch):
    from types import SimpleNamespace

    class FakeChannelDB:
        async def is_channel_banned(self, _chat_id):
            return None

    async def always_admin(_cli, _chat_id):
        return True

    async def no_shortener(_cli, _msg):
        return False

    gen_calls = []

    async def no_canonical(_msg, _fwd):
        return None, FakeMessage(), False

    async def unexpected_gen(*_args, **_kwargs):
        gen_calls.append(True)
        return {"online_link": "x", "stream_link": "y", "media_name": "n", "media_size": "1 B"}

    async def run_now(bot, message, handler, *args, **kwargs):
        await handler(bot, message, *args, **kwargs)

    monkeypatch.setattr(Var, "CHANNEL", True)
    monkeypatch.setattr(Var, "BANNED_CHANNELS", set())
    monkeypatch.setattr(stream, "db", FakeChannelDB())
    monkeypatch.setattr(stream, "is_admin", always_admin)
    monkeypatch.setattr(stream, "get_shortener_status", no_shortener)
    monkeypatch.setattr(stream, "get_or_create_canonical_file", no_canonical)
    monkeypatch.setattr(stream, "gen_links", unexpected_gen)
    monkeypatch.setattr(stream, "handle_rate_limited_request", run_now)

    msg = SimpleNamespace(
        id=15,
        chat=Chat(id=-10055, type=ChatType.CHANNEL, title="Chan"),
        sender_chat=SimpleNamespace(id=-10055),
        from_user=None,
        document=SimpleNamespace(file_unique_id=None),
        audio=None,
        photo=None,
        sticker=None,
        animation=None,
        video=None,
        voice=None,
        video_note=None,
    )
    await stream.channel_receive_handler(as_client(FakeClient()), as_message(msg))
    assert gen_calls == []


async def test_private_receive_handler_ignores_anonymous_message(monkeypatch):
    called = []

    async def fail_validate(*_args, **_kwargs):
        called.append("validate")
        return False

    async def run_now(bot, message, handler, *args, **kwargs):
        await handler(bot, message, *args, **kwargs)

    monkeypatch.setattr(stream, "validate_request_common", fail_validate)
    monkeypatch.setattr(stream, "handle_rate_limited_request", run_now)
    msg = FakeMessage(from_user=None, chat=Chat(id=50, type=ChatType.PRIVATE))
    await stream.private_receive_handler(as_client(FakeClient()), as_message(msg))
    assert called == []
    assert msg.replies == []


async def test_check_banned_returns_false_for_banned_user_and_true_without_from_user(monkeypatch):
    async def banned(_uid):
        return {"reason": "spam", "banned_at": "2026-01-01"}

    monkeypatch.setattr(decorators.db, "is_user_banned", banned)
    anon = FakeMessage(from_user=None)
    assert await decorators.check_banned(None, as_message(anon)) is True
    assert anon.replies == []

    user_msg = FakeMessage(from_user=User(id=7, first_name="Ada"))
    assert await decorators.check_banned(None, as_message(user_msg)) is False
    assert len(user_msg.replies) == 1
    assert "spam" in user_msg.replies[0]


@pytest.mark.parametrize(("is_member", "expected"), [(False, False), (True, True)])
async def test_force_channel_restricted_checks_is_member(monkeypatch, is_member, expected):
    from types import SimpleNamespace

    from pyrogram.enums import ChatMemberStatus

    class MemberClient(FakeClient):
        async def get_chat_member(self, chat_id, user_id):
            return SimpleNamespace(status=ChatMemberStatus.RESTRICTED, is_member=is_member)

    chat = Chat(id=-100123, type=ChatType.CHANNEL, title="ReqChan", invite_link="https://t.me/+req")
    monkeypatch.setattr(Var, "FORCE_CHANNEL_ID", -100123)
    monkeypatch.setattr(force_channel, "_force_link", None)
    monkeypatch.setattr(force_channel, "_force_title", None)
    msg = FakeMessage(from_user=User(id=5, first_name="Ada"))
    assert await force_channel.force_channel_check(as_client(MemberClient(chat)), as_message(msg)) is expected
    assert bool(msg.replies) is (not expected)


async def test_force_channel_flood_wait_logs_warning_and_replies_retry_later(monkeypatch):
    warnings = []
    errors = []

    class FloodMemberClient(FakeClient):
        async def get_chat_member(self, chat_id, user_id):
            raise FloodWait(value=10)

    async def no_sleep(_delay):
        pass

    monkeypatch.setattr(Var, "FORCE_CHANNEL_ID", -100123)
    monkeypatch.setattr(flood_wait.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(force_channel.logger, "warning", lambda msg, *a, **kw: warnings.append(msg))
    monkeypatch.setattr(force_channel.logger, "error", lambda msg, *a, **kw: errors.append(msg))

    msg = FakeMessage(from_user=User(id=5, first_name="Ada"))
    assert await force_channel.force_channel_check(as_client(FloodMemberClient()), as_message(msg)) is False
    assert errors == []
    assert any("rate-limited" in w for w in warnings)
    assert len(msg.replies) == 1
    assert "try again" in msg.replies[0].lower()


async def test_process_batch_truncates_oversized_chat_title_in_dm_prefix(monkeypatch):
    from pyrogram.enums import MessageMediaType

    async def fetch_one(_bot, _chat_id, batch_ids, *, deadline=None):
        return [Message(id=batch_ids[0], media=MessageMediaType.DOCUMENT)]

    async def fake_single(*_args, **_kwargs):
        return {"online_link": "https://example.invalid/" + ("a" * 3900)}

    monkeypatch.setattr(stream, "fetch_messages", fetch_one)
    monkeypatch.setattr(stream, "process_single", fake_single)

    bot = FakeClient()
    msg = FakeMessage(
        chat=Chat(id=-10055, type=ChatType.SUPERGROUP, title="T" * 1000),
        from_user=User(id=5, first_name="Ada"),
    )
    await stream.process_batch(as_client(bot), as_message(msg), 1, 1, as_message(FakeStatus()), False)
    import re
    from urllib.parse import urlsplit

    assert len(bot.sent) == 1
    assert bot_utils.utf16_len(bot.sent[0]["text"]) <= 4096
    urls = re.findall(r'https://[^\s"<>]+', bot.sent[0]["text"])
    assert any(urlsplit(url).hostname == "example.invalid" for url in urls)


async def test_list_authorized_chunks_batches_of_200_and_formats_names(monkeypatch):
    from types import SimpleNamespace

    replies = record_replies(monkeypatch)
    batches = []

    async def fake_list_allowed():
        return [
            {"user_id": i, "authorized_by": 1, "authorized_at": "2026-01-01"}
            for i in range(1, 206)
        ]

    class BatchClient(FakeClient):
        async def get_users(self, target):
            if isinstance(target, list):
                batches.append(len(target))
                return [
                    SimpleNamespace(id=uid, username=f"u_{uid}" if uid == 1 else None, first_name=f"Name_{uid}")
                    for uid in target
                    if uid != 205
                ]
            return User(id=target, first_name="Fallback_User")

    monkeypatch.setattr(admin, "list_allowed", fake_list_allowed)
    await admin.list_authorized_command(as_client(BatchClient()), as_message(FakeMessage()))
    assert batches == [200, 5]
    assert len(replies) == 1
    assert r"@u\_1" in replies[0]
    assert r"Fallback\_User" in replies[0]


def test_shell_caption_tiny_limit_returns_plain_text_without_html_tags():
    caption = admin._shell_caption("echo <b>hi</b>", limit=10)
    assert len(caption) <= 10
    assert "<" not in caption
    assert ">" not in caption


async def test_read_stream_capped_marks_truncation_only_when_dropped():
    exact = asyncio.StreamReader()
    exact.feed_data(b"0123456789")
    exact.feed_eof()
    assert await admin._read_stream_capped(exact, 10) == b"0123456789"

    overflow = asyncio.StreamReader()
    overflow.feed_data(b"0123456789extra")
    overflow.feed_eof()
    assert await admin._read_stream_capped(overflow, 10) == b"0123456789\n...[output truncated]"


async def test_shell_command_handles_process_lookup_error_and_rebuilds_bytesio_on_retry(monkeypatch):
    from io import BytesIO

    positions = []

    class GoneProc:
        pid = None

        async def communicate(self):
            raise TimeoutError

        def kill(self):
            raise ProcessLookupError

        async def wait(self):
            return -9

    async def spawn_timeout(*_args, **_kwargs):
        return GoneProc()

    monkeypatch.setattr(admin.asyncio, "create_subprocess_shell", spawn_timeout)
    monkeypatch.setattr(admin.os, "name", "nt")
    status_holder = []

    async def capture_reply(msg, **kwargs):
        st = FakeStatus()
        status_holder.append((st, kwargs.get("text")))
        return st

    monkeypatch.setattr(admin, "reply", capture_reply)
    await admin.run_shell_command(as_client(object()), as_message(FakeMessage(text="/shell sleep 1")))
    assert status_holder[-1][0].edits
    assert "timed out" in status_holder[-1][0].edits[0].lower()

    class BigProc:
        async def communicate(self):
            return (b"x" * 5000, b"")

    class RetryDocMessage(FakeMessage):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.attempts = 0

        async def reply_document(self, doc, **_kwargs):
            assert isinstance(doc, BytesIO)
            positions.append((doc, doc.tell()))
            doc.read()
            self.attempts += 1
            if self.attempts == 1:
                raise FloodWait(value=0)

    async def spawn_big(*_args, **_kwargs):
        return BigProc()

    async def no_sleep(_delay):
        pass

    monkeypatch.setattr(admin.asyncio, "create_subprocess_shell", spawn_big)
    monkeypatch.setattr(flood_wait.asyncio, "sleep", no_sleep)
    doc_msg = RetryDocMessage(text="/shell cat big")
    await admin.run_shell_command(as_client(object()), as_message(doc_msg))
    assert len(positions) == 2
    assert positions[0][0] is not positions[1][0]
    assert positions[0][1] == 0
    assert positions[1][1] == 0


async def test_process_batch_sends_dm_even_when_prefix_does_not_fit(monkeypatch):
    from types import SimpleNamespace

    long_url = "https://example.invalid/?" + "&" * 800

    async def fetch_one(_cli, _chat_id, _ids, **_kwargs):
        return [SimpleNamespace(id=1, media=True)]

    async def fake_single(_bot, _msg, _file_msg, _status, _is_batch, **_kwargs):
        return {"online_link": long_url}

    monkeypatch.setattr(stream, "fetch_messages", fetch_one)
    monkeypatch.setattr(stream, "process_single", fake_single)

    bot = FakeClient()
    msg = FakeMessage(
        chat=Chat(id=-10055, type=ChatType.SUPERGROUP, title="T" * 100),
        from_user=User(id=5, first_name="Ada"),
    )
    await stream.process_batch(as_client(bot), as_message(msg), 1, 1, as_message(FakeStatus()), False)
    assert len(bot.sent) == 1
    assert "Batch Links from" not in bot.sent[0]["text"]
    assert bot_utils.utf16_len(bot.sent[0]["text"]) <= 4096

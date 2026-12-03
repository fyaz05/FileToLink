"""Optional-field guards: a malformed update must degrade, never crash.

The first group changes what a handler does and fails against the pre-guard
code. The second only replaces an exception the surrounding ``try`` already
swallowed. The third covers the stream handlers.
"""
from typing import cast

import pytest
from pyrogram.client import Client
from pyrogram.enums import ChatType
from pyrogram.types import Chat, ChatPreview, Message, User

from Thunder.bot.plugins import admin, callbacks, common, stream
from Thunder.utils import bot_utils, force_channel
from Thunder.utils import rate_limiter as rate_limiter_module
from Thunder.utils.messages import (
    MSG_BAN_USAGE, MSG_DEAUTHORIZE_USAGE, MSG_ERROR_GENERIC,
    MSG_INVALID_BROADCAST_CMD, MSG_SHELL_USAGE, MSG_UNBAN_USAGE, MSG_WELCOME
)
from Thunder.vars import Var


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

    async def reply_text(self, text=None, **kwargs):
        self.replies.append(text)
        return self


def record_replies(monkeypatch):
    """Capture what an admin handler sends through ``reply``."""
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
    await admin.broadcast_handler(cast(Client, object()), cast(Message, msg))
    assert replies == [MSG_INVALID_BROADCAST_CMD]
    assert sent == []


@pytest.mark.parametrize(("handler", "usage"), [
    (admin.deauthorize_command, MSG_DEAUTHORIZE_USAGE),
    (admin.ban_command, MSG_BAN_USAGE),
    (admin.unban_command, MSG_UNBAN_USAGE),
    (admin.run_shell_command, MSG_SHELL_USAGE),
])
async def test_owner_commands_without_a_command_list_show_usage(monkeypatch, handler, usage):
    replies = record_replies(monkeypatch)
    await handler(cast(Client, object()), cast(Message, FakeMessage(command=None)))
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
    await admin.restart_bot(cast(Client, object()), cast(Message, FakeMessage(chat=chat)))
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
    await common.start_command(cast(Client, object()), cast(Message, msg))
    assert len(msg.replies) == 1
    assert "not for your account" in msg.replies[0]
    assert token_col.updates == []


async def test_start_without_a_command_list_still_sends_the_welcome(monkeypatch):
    await allow(monkeypatch)

    async def no_force_channel(bot):
        return None, None

    monkeypatch.setattr(common, "get_force_info", no_force_channel)
    msg = FakeMessage(command=None)
    await common.start_command(cast(Client, object()), cast(Message, msg))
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
    await common.dc_command(cast(Client, object()), cast(Message, msg))
    assert seen == [user]


# Guards that replace an already-swallowed exception

async def test_authorize_without_a_sender_is_refused(monkeypatch):
    replies = record_replies(monkeypatch)
    calls = []

    async def fake_authorize(user_id, authorized_by):
        calls.append((user_id, authorized_by))
        return True

    monkeypatch.setattr(admin, "authorize", fake_authorize)
    msg = FakeMessage(command=["authorize", "42"], from_user=None)
    await admin.authorize_command(cast(Client, object()), cast(Message, msg))
    assert replies == [MSG_ERROR_GENERIC]
    assert calls == []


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


async def test_is_admin_is_false_before_the_client_is_started():
    cli = FakeClient()
    assert await bot_utils.is_admin(cast(Client, cli), -100123) is False
    assert cli.memberships == []


async def test_no_notification_is_sent_without_a_chat():
    bot = FakeClient()
    msg = FakeMessage(from_user=User(id=5, first_name="Ada"), chat=None)
    result = await rate_limiter_module._send_notification(
        cast(Client, bot), cast(Message, msg), "wait {wait_estimate}", "fid")
    assert result is None
    assert bot.sent == []


async def test_a_chat_preview_yields_no_join_button(monkeypatch):
    preview = ChatPreview(title="Preview", type=ChatType.CHANNEL.value, members_count=0)
    cli = FakeClient(preview)
    monkeypatch.setattr(Var, "FORCE_CHANNEL_ID", -100123)
    assert await callbacks.get_force_channel_button(cast(Client, cli)) is None
    assert cli.requested == [-100123]


async def test_a_chat_preview_yields_no_force_info(monkeypatch):
    preview = ChatPreview(title="Preview", type=ChatType.CHANNEL.value, members_count=0)
    cli = FakeClient(preview)
    monkeypatch.setattr(Var, "FORCE_CHANNEL_ID", -100123)
    monkeypatch.setattr(force_channel, "_force_link", None)
    monkeypatch.setattr(force_channel, "_force_title", None)
    assert await force_channel.get_force_info(cast(Client, cli)) == (None, None)
    assert cli.requested == [-100123]


async def test_a_full_chat_still_yields_a_join_button(monkeypatch):
    chat = Chat(id=-100123, type=ChatType.CHANNEL, title="Chan",
                invite_link="https://t.me/+abc")
    cli = FakeClient(chat)
    monkeypatch.setattr(Var, "FORCE_CHANNEL_ID", -100123)
    button = await callbacks.get_force_channel_button(cast(Client, cli))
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
    assert await force_channel.get_force_info(cast(Client, cli)) == ("https://t.me/chan", "Chan")


# Stream handlers: a message with no chat (ID) is ignored, never a crash

class FakeStreamBot:
    def __init__(self):
        self.fetched = []
        self.sent = []

    async def get_messages(self, chat_id, message_ids):
        self.fetched.append((chat_id, message_ids))
        return []

    async def send_message(self, **kwargs):
        self.sent.append(kwargs)


class FakeStatus:
    def __init__(self):
        self.edits = []

    async def edit_text(self, text, **kwargs):
        self.edits.append(text)


NO_CHAT = [None, Chat(id=None, type=ChatType.SUPERGROUP)]
NO_CHAT_IDS = ["no-chat", "chat-without-id"]


def stub_link_handler(monkeypatch, *, user_exists):
    """Run link_handler inline, with the user in (or out of) the database."""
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
    stub_link_handler(monkeypatch, user_exists=True)
    admin_calls = []

    async def not_admin(client, chat_id):
        admin_calls.append(chat_id)
        return False

    monkeypatch.setattr(stream, "is_admin", not_admin)
    msg = FakeMessage(chat=chat, from_user=User(id=5, first_name="Ada"))
    await stream.link_handler(cast(Client, object()), cast(Message, msg))
    assert msg.replies == []
    assert admin_calls == []


async def test_a_link_request_before_the_client_is_started_is_ignored(monkeypatch):
    stub_link_handler(monkeypatch, user_exists=False)
    msg = FakeMessage(chat=Chat(id=-100123, type=ChatType.SUPERGROUP),
                      from_user=User(id=5, first_name="Ada"))
    await stream.link_handler(cast(Client, FakeClient()), cast(Message, msg))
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
    await stream.channel_receive_handler(cast(Client, object()), cast(Message, msg))
    assert db.checked == []


@pytest.mark.parametrize("chat", NO_CHAT, ids=NO_CHAT_IDS)
async def test_a_batch_without_a_chat_id_is_ignored(chat):
    bot = FakeStreamBot()
    status = FakeStatus()
    msg = FakeMessage(chat=chat, from_user=User(id=5, first_name="Ada"))
    await stream.process_batch(
        cast(Client, bot), cast(Message, msg), 1, 2, cast(Message, status), False)
    assert status.edits == []
    assert bot.fetched == []
    assert bot.sent == []
    assert msg.replies == []


def stub_single_pipeline(monkeypatch):
    """Stub the canonical/link pipeline; return the owner alerts it would send."""
    alerts = []

    async def fake_notify_own(cli, text):
        alerts.append(text)

    async def fake_canonical(file_msg, forward):
        return None, FakeMessage(), False

    async def fake_gen_links(message, shortener=None):
        return {"media_name": "n", "media_size": "1 B",
                "online_link": "https://o", "stream_link": "https://s"}

    monkeypatch.setattr(stream, "notify_own", fake_notify_own)
    monkeypatch.setattr(stream, "get_or_create_canonical_file", fake_canonical)
    monkeypatch.setattr(stream, "gen_links", fake_gen_links)
    return alerts


async def test_a_file_request_without_a_chat_is_skipped_without_alerting(monkeypatch):
    alerts = stub_single_pipeline(monkeypatch)
    msg = FakeMessage(chat=None, from_user=User(id=5, first_name="Ada"))
    result = await stream.process_single(
        cast(Client, FakeStreamBot()), cast(Message, msg), cast(Message, FakeMessage()),
        None, False)
    assert result is None
    assert msg.replies == []
    assert alerts == []


async def test_a_source_without_a_sender_or_a_chat_sends_no_channel_links(monkeypatch):
    alerts = stub_single_pipeline(monkeypatch)
    msg = FakeMessage(chat=Chat(id=-100123, type=ChatType.SUPERGROUP),
                      from_user=User(id=5, first_name="Ada"))
    result = await stream.process_single(
        cast(Client, FakeStreamBot()), cast(Message, msg), cast(Message, FakeMessage()),
        None, False, original_request_msg=cast(Message, FakeMessage(chat=None)))
    assert result is not None
    assert msg.replies == []
    assert alerts == []

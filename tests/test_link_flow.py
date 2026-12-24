"""Links survive side failures, non-files are refused, and names are shown as written."""
from types import SimpleNamespace
from typing import cast

import pytest
from pyrogram.client import Client
from pyrogram.enums import ChatType, ParseMode
from pyrogram.errors import UserIsBlocked
from pyrogram.parser import Parser
from pyrogram.types import Message

from Thunder.bot.plugins import stream
from Thunder.utils import bot_utils
from Thunder.utils.bot_utils import escape_markdown
from Thunder.utils.messages import MSG_ERROR_NO_FILE, MSG_ERROR_PROCESSING_MEDIA, MSG_NEW_FILE_REQUEST

RECORD = {"file_name": "a.mkv", "file_size": 1, "public_hash": "a" * 20, "canonical_message_id": 5}
MEDIA_KINDS = ("audio", "document", "photo", "sticker", "animation", "video", "voice", "video_note")


def make_message(*, error=None, **fields):
    async def reply_text(text=None, **_kwargs):
        if error is not None:
            raise error
        message.replies.append(text)
        return message

    async def edit_text(text, **_kwargs):
        message.edits.append(text)
        return message

    async def delete():
        message.deleted = True

    message = SimpleNamespace(
        id=1, replies=[], edits=[], deleted=False, media=None, text="/link", reply_to_message=None,
        chat=SimpleNamespace(id=9, type=ChatType.PRIVATE, title=None),
        from_user=SimpleNamespace(id=9, full_name="Ada", username="ada", first_name="Ada"),
        reply_text=reply_text, edit_text=edit_text, delete=delete,
        **dict.fromkeys(MEDIA_KINDS))
    vars(message).update(fields)
    return message


@pytest.fixture
def pipeline(monkeypatch):
    """A stored file and a storage channel that refuses the log entry; returns the owner alerts."""
    alerts = []

    async def stored(*_args):
        return dict(RECORD), None, True

    async def refuse(**_kwargs):
        raise RuntimeError("storage channel refused the log entry")

    async def alert(*args):
        alerts.append(args)

    monkeypatch.setattr(stream, "get_or_create_canonical_file", stored)
    monkeypatch.setattr(stream, "StreamBot", SimpleNamespace(send_message=refuse))
    monkeypatch.setattr(stream, "notify_own", alert)
    return alerts


async def process(message, status=None, **kwargs):
    return await stream.process_single(
        cast(Client, None), cast(Message, message), cast(Message, message),
        cast(Message, status) if status else None, False, **kwargs)


async def test_a_failed_log_entry_does_not_fail_a_finished_link(pipeline):
    """Regression: the user got the link and then an error message."""
    message, status = make_message(), make_message()
    assert await process(message, status) is not None
    assert len(message.replies) == 1
    assert status.edits == []
    assert status.deleted
    assert pipeline == []


async def test_a_failed_log_entry_does_not_drop_a_batch_link(pipeline):
    """Regression: the link was missing from the batch and counted as failed."""
    links = await process(make_message(), deliver=False)
    assert links is not None
    assert links["online_link"]


async def test_a_user_who_blocked_the_bot_is_not_a_critical_error(pipeline):
    assert await process(make_message(error=UserIsBlocked())) is None
    assert pipeline == []


async def test_a_message_without_a_file_is_never_copied(monkeypatch):
    """Regression: /link on a poll posted it to the storage channel and left it there."""
    async def copy(_message):
        pytest.fail("must not copy")

    monkeypatch.setattr(stream, "fwd_media", copy)
    poll, status = make_message(media="poll"), make_message()
    assert await process(poll, status) is None
    assert status.edits == [MSG_ERROR_PROCESSING_MEDIA]


async def test_link_on_a_poll_says_there_is_no_file(monkeypatch):
    async def allowed(*_args):
        return False

    async def yes(*_args):
        return True

    async def run_now(bot, message, handler, **_kwargs):
        await handler(bot, message)

    monkeypatch.setattr(stream, "validate_request_common", allowed)
    monkeypatch.setattr(stream, "is_admin", yes)
    monkeypatch.setattr(stream, "db", SimpleNamespace(is_user_exist=yes))
    monkeypatch.setattr(stream, "handle_rate_limited_request", run_now)
    message = make_message(
        chat=SimpleNamespace(id=-5, type=ChatType.SUPERGROUP, title="G"),
        reply_to_message=make_message(media="poll"))
    await stream.link_handler(cast(Client, None), cast(Message, message))
    assert message.replies == [MSG_ERROR_NO_FILE]


async def test_a_batch_edits_its_status_once_per_step(monkeypatch):
    """Regression: a progress edit was replaced by the next one at once."""
    async def fetch(_bot, _chat_id, ids, **_kwargs):
        return [make_message(id=i, document=object()) for i in ids]

    async def single(*_args, **_kwargs):
        return {"online_link": "https://example.invalid/x"}

    monkeypatch.setattr(stream, "fetch_messages", fetch)
    monkeypatch.setattr(stream, "process_single", single)
    status = make_message()
    await stream.process_batch(
        cast(Client, None), cast(Message, make_message()), 1, 20, cast(Message, status), False)
    assert len(status.edits) == 3, "two batches and the result"


NAMES = [
    "some_user", "a__b", "**x**", "[x](y)", "Bob] (x) [", "a`b`c.mkv", "<b>x", "R&D", "&lt;x", "a\\b", "x!",
    ">q", "a--b", "tail\\", "_", "~~", "||s||", "a>b<c", "*", "\\`", "__init__.py",
]


@pytest.mark.parametrize("name", NAMES)
async def test_names_are_shown_as_written(name):
    """Regression: a backtick in a file name or a bracket in a user name broke the message."""
    parser = Parser(cast(Client, None))
    source = MSG_NEW_FILE_REQUEST.format(
        source_info=escape_markdown(name), id_=42, online_link="https://h/d", stream_link="https://h/w")
    assert f"Source: {name}\n" in (await parser.parse(source))["message"]

    links = stream._links_text(
        {"media_name": name, "media_size": "1 MB", "online_link": "https://h/d", "stream_link": "https://h/w"})
    assert f"{name}\n" in (await parser.parse(links, ParseMode.MARKDOWN))["message"]


async def test_admin_status_is_cached_only_once_confirmed(monkeypatch):
    monkeypatch.setattr(bot_utils, "_admin_cache", bot_utils.TTLCache(300, 4))
    statuses = iter([bot_utils.ChatMemberStatus.MEMBER, bot_utils.ChatMemberStatus.ADMINISTRATOR])
    lookups = []

    async def get_chat_member(chat_id, _user_id):
        lookups.append(chat_id)
        return SimpleNamespace(status=next(statuses))

    client = cast(Client, SimpleNamespace(me=SimpleNamespace(id=1), get_chat_member=get_chat_member))
    assert [await bot_utils.is_admin(client, -5) for _ in range(3)] == [False, True, True]
    assert lookups == [-5, -5]

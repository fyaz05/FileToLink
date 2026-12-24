"""Link generation and the small bot actions the plugins share.

Builds canonical and shortened links, checks channel membership, and sends the
notifications that go to the owner or the log channel.
"""

import asyncio
import contextlib
import hashlib
import re
import unicodedata
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any
from urllib.parse import quote

from pyrogram import Client
from pyrogram.enums import ChatMemberStatus
from pyrogram.errors import MessageDeleteForbidden, MessageNotModified
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message, User

from Thunder.utils.database import db
from Thunder.utils.file_properties import get_fname, get_fsize, get_uniqid
from Thunder.utils.flood_wait import with_flood_retry
from Thunder.utils.human_readable import humanbytes
from Thunder.utils.logger import logger
from Thunder.utils.messages import MSG_BUTTON_GET_HELP, MSG_DC_UNKNOWN, MSG_DC_USER_INFO, MSG_NEW_USER
from Thunder.utils.shortener import shorten
from Thunder.utils.task_utils import cancel_and_join
from Thunder.utils.ttl_cache import TTLCache
from Thunder.vars import Var

FALLBACK_HASH_LENGTH = 8
_URL_UNSAFE_RE = re.compile(r"[\s/\\?#%:*\"<>|()\[\]{},;=&@+!'`]+")
_URL_MULTI_DASH_RE = re.compile(r"-{2,}")
_URL_MULTI_DOT_RE = re.compile(r"\.{2,}")
_URL_DOT_DASH_RE = re.compile(r"-*\.-+|-+\.-*")
_URL_BLOCKED_CHARS = frozenset(
    (*range(0x20), 0x7F, *range(0x80, 0xA0), 0x200B, *range(0x202A, 0x202F), *range(0x2066, 0x206A), 0xFEFF)
)
_URL_SIMPLE_EXT_RE = re.compile(r"^\.[0-9A-Za-z]{1,10}\Z")
_URL_COMPOUND_EXTS = (".tar.gz", ".tar.xz", ".tar.bz2", ".tar.zst")
_URL_STEM_MAX_CHARS = 100
_URL_NAME_MAX_ENCODED_BYTES = 180


def _split_url_extension(name: str) -> tuple[str, str]:
    lower = name.lower()
    for ext in _URL_COMPOUND_EXTS:
        if lower.endswith(ext):
            return name[:-len(ext)], ext
    stem, dot, tail = name.rpartition(".")
    if dot and _URL_SIMPLE_EXT_RE.fullmatch(f".{tail}"):
        return stem, f".{tail.lower()}"
    return name, ""


def format_url_filename(file_name: str) -> str:
    """Build a readable, bounded RFC 3986 path segment while keeping the extension."""
    raw = unicodedata.normalize("NFC", str(file_name))
    cleaned = "".join(ch for ch in raw if ord(ch) not in _URL_BLOCKED_CHARS)
    cleaned = _URL_UNSAFE_RE.sub("-", cleaned)
    cleaned = _URL_MULTI_DOT_RE.sub(".", cleaned)
    cleaned = _URL_MULTI_DASH_RE.sub("-", cleaned)
    cleaned = _URL_DOT_DASH_RE.sub(".", cleaned)
    cleaned = _URL_MULTI_DOT_RE.sub(".", cleaned)
    cleaned = cleaned.strip("-_ ")

    stem, ext = _split_url_extension(cleaned)
    stem = stem.strip(".-_ ")[:_URL_STEM_MAX_CHARS].rstrip(".-_ ") or "file"

    while True:
        candidate = f"{stem or 'file'}{ext}"
        encoded = quote(candidate, safe="-_.~")
        if len(encoded) <= _URL_NAME_MAX_ENCODED_BYTES or not stem:
            return encoded
        stem = stem[:-1].rstrip(".-_ ")


def build_media_paths(token: str, file_name: str) -> tuple[str, str, str]:
    """Return (download_path, stream_path, preview_path) for a token and filename."""
    slug = format_url_filename(file_name)
    return f"/d/{token}/{slug}", f"/s/{token}/{slug}", f"/w/{token}/{slug}"


def build_fallback_tag(message_id: int, file_unique_id: str) -> str:
    digest = hashlib.sha256(f"{message_id}:{file_unique_id}".encode()).hexdigest()
    return digest[:FALLBACK_HASH_LENGTH]


def build_fallback_token(message_id: int, file_unique_id: str) -> str:
    return f"{message_id}-{build_fallback_tag(message_id, file_unique_id)}"


def escape_markdown(text: str, *, code: bool = False, html: bool = True) -> str:
    """Escape text for a wzgram Markdown message so it is shown as written.

    `code` is for text inside backticks. Pass `html=False` when the message is sent with
    ParseMode.MARKDOWN; the default mode reads HTML too.
    """
    if html:
        text = text.replace("&", "&amp;").replace("<", "&lt;")
    if code:
        return re.sub(r"[\\`>]", r"\\\g<0>", text)
    # wzgram keeps the backslash before a lone * _ ~ | or -, which is not markup.
    return re.sub(r"[\\`\[\]!>]|([*_~|-])(?=\1)|(?<=([*_~|-]))\2", r"\\\g<0>", text)


def utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


async def _build_links(
    *,
    download_path: str,
    stream_path: str,
    media_name: str,
    media_size: str,
    shortener: bool = True
) -> dict[str, str]:
    base_url = Var.URL.rstrip("/")
    slink = f"{base_url}{stream_path}"
    olink = f"{base_url}{download_path}"

    if shortener and getattr(Var, "SHORTEN_MEDIA_LINKS", False):
        try:
            s_results = await asyncio.gather(shorten(slink), shorten(olink), return_exceptions=True)
            for outcome in s_results:
                if isinstance(outcome, BaseException) and not isinstance(outcome, Exception):
                    raise outcome
            if isinstance(s_results[0], str) and s_results[0]:
                slink = s_results[0]
            else:
                logger.warning(f"Failed to shorten stream_link: {s_results[0]}")
            if isinstance(s_results[1], str) and s_results[1]:
                olink = s_results[1]
            else:
                logger.warning(f"Failed to shorten online_link: {s_results[1]}")
        except Exception as e:
            logger.error(f"Error during link shortening: {e}", exc_info=True)

    return {"stream_link": slink, "online_link": olink, "media_name": media_name, "media_size": media_size}


async def gen_canonical_links(
    *,
    file_name: str,
    file_size: int,
    public_hash: str,
    shortener: bool = True
) -> dict[str, str]:
    media_name = str(file_name)
    media_size = humanbytes(file_size)
    download_path, _, preview_path = build_media_paths(public_hash, media_name)
    return await _build_links(
        download_path=download_path,
        stream_path=preview_path,
        media_name=media_name,
        media_size=media_size,
        shortener=shortener
    )



_storage_gate = asyncio.Lock()


async def send_to_storage[T](call: Callable[[], Awaitable[T]], *, attempts: int = 2) -> T:
    """Send to the storage channel one message at a time.

    Parallel senders would share one flood wait, then use up each other's retry.
    """
    async with _storage_gate:
        return await with_flood_retry(call, attempts=attempts)


async def notify_own(cli: Client, txt: str):
    o_ids = Var.OWNER_ID if isinstance(Var.OWNER_ID, (list, tuple, set)) else [Var.OWNER_ID]
    targets = [oid for oid in o_ids if oid]

    async def send_with_flood_wait(chat_id: int):
        await with_flood_retry(lambda: cli.send_message(chat_id=chat_id, text=txt))

    tasks = [send_with_flood_wait(oid) for oid in targets]
    if hasattr(Var, 'BIN_CHANNEL') and isinstance(Var.BIN_CHANNEL, int) and Var.BIN_CHANNEL != 0:
        tasks.append(send_to_storage(lambda: cli.send_message(chat_id=Var.BIN_CHANNEL, text=txt)))
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


async def reply_user_err(msg: Message, err_txt: str):
    await with_flood_retry(
        lambda: msg.reply_text(
            text=err_txt,
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton(MSG_BUTTON_GET_HELP, callback_data="help_command")]]
            ),
            disable_web_page_preview=True,
        ),
    )


async def safe_edit_message(message: Message, text: str, *, attempts: int = 2, **kwargs):
    try:
        return await with_flood_retry(
            lambda: message.edit_text(text, **kwargs),
            attempts=attempts,
        )
    except MessageNotModified:
        return message
    except MessageDeleteForbidden:
        logger.debug(f"Failed to edit message {message.id} due to permissions.")
    except Exception as e:
        logger.error(f"Error editing message {message.id}: {e}", exc_info=True)
    return None


async def safe_delete_message(message: Message, *, attempts: int = 2) -> None:
    try:
        await with_flood_retry(
            lambda: message.delete(),
            attempts=attempts,
        )
    except MessageDeleteForbidden:
        logger.debug(f"Failed to delete message {message.id} due to permissions.")
    except Exception as e:
        logger.error(f"Error deleting message {message.id}: {e}", exc_info=True)


# Kept so that running tasks are not garbage-collected and shutdown can drain them.
background_tasks: set[asyncio.Task[None]] = set()


def run_in_background(work: Coroutine[Any, Any, None]) -> None:
    """Do slow work without holding the update worker that commands also need."""
    task = asyncio.create_task(work)
    background_tasks.add(task)
    task.add_done_callback(background_tasks.discard)


async def drain_background_tasks(grace: float) -> None:
    """Let running tasks finish for `grace` seconds, then cancel the rest."""
    with contextlib.suppress(TimeoutError):
        async with asyncio.timeout(grace):
            # Finished work may have started more, such as its log entry.
            while background_tasks:
                await asyncio.wait(background_tasks)
    await cancel_and_join(background_tasks)


async def _alert_new_user(cli: Client, uid: int, fname: str | None) -> None:
    try:
        await send_to_storage(
            lambda: cli.send_message(
                chat_id=Var.BIN_CHANNEL,
                text=MSG_NEW_USER.format(first_name=escape_markdown(fname or "Unknown"), user_id=uid),
            )
        )
    except Exception as e:
        logger.error(f"Telegram error sending new-user alert for user {uid}: {e}", exc_info=True)


async def log_newusr(cli: Client, uid: int, fname: str | None):
    try:
        is_new = await db.add_user(uid)
    except Exception as e:
        logger.error(f"Database error in log_newusr for user {uid}: {e}", exc_info=True)
        return
    if is_new:
        run_in_background(_alert_new_user(cli, uid, fname))


async def gen_links(fwd_msg: Message, shortener: bool = True) -> dict[str, str]:
    fid = fwd_msg.id
    uniq_id = get_uniqid(fwd_msg)
    if not uniq_id:
        raise ValueError(f"Message {fid} has no file_unique_id")
    m_name_raw = get_fname(fwd_msg)
    m_name = m_name_raw.decode('utf-8', errors='replace') if isinstance(m_name_raw, bytes) else str(m_name_raw)
    m_size_hr = humanbytes(get_fsize(fwd_msg))
    token = build_fallback_token(fid, uniq_id)
    download_path, _, preview_path = build_media_paths(token, m_name)
    return await _build_links(
        download_path=download_path,
        stream_path=preview_path,
        media_name=m_name,
        media_size=m_size_hr,
        shortener=shortener
    )


async def gen_dc_txt(usr: User) -> str:
    dc_id_val = usr.dc_id if usr.dc_id is not None else MSG_DC_UNKNOWN
    return MSG_DC_USER_INFO.format(
        user_name=escape_markdown(usr.first_name or 'User'), user_id=usr.id, dc_id=dc_id_val)


async def get_user(cli: Client, qry: Any) -> User | None:
    target: int | str | None = None
    if isinstance(qry, str):
        if qry.startswith('@'):
            target = qry
        elif qry.isascii() and qry.isdigit():
            try:
                target = int(qry)
            except ValueError:
                return None
    elif isinstance(qry, int) and not isinstance(qry, bool):
        target = qry
    if target is None:
        return None
    result = await with_flood_retry(lambda: cli.get_users(target))
    return result if isinstance(result, User) else None


# Confirmed rights only, so making the bot an admin takes effect at once.
_admin_cache: TTLCache[tuple[int, int], bool] = TTLCache(300, 4096)


async def is_admin(cli: Client, chat_id_val: int) -> bool:
    me = cli.me
    if me is None:
        return False
    key = (me.id, chat_id_val)
    if key in _admin_cache:
        return True
    try:
        member = await with_flood_retry(lambda: cli.get_chat_member(chat_id_val, me.id))
    except Exception:
        return False
    if member is None:
        return False
    if member.status not in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER):
        return False
    _admin_cache.set(key, True)
    return True


async def reply(msg: Message, **kwargs):
    return await with_flood_retry(lambda: msg.reply_text(**kwargs, disable_web_page_preview=True))

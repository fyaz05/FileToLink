"""Link generation and the small bot actions the plugins share.

Builds canonical and shortened links, checks channel membership, and sends the
notifications that go to the owner or the log channel.
"""

import asyncio
from typing import Any
from urllib.parse import quote

from pyrogram import Client
from pyrogram.enums import ChatMemberStatus
from pyrogram.errors import MessageDeleteForbidden, MessageNotModified
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message, User

from Thunder.utils.database import db
from Thunder.utils.file_properties import get_fname, get_fsize, get_hash
from Thunder.utils.flood_wait import DEFAULT_MAX_FLOOD_WAIT_SECONDS, with_flood_retry
from Thunder.utils.human_readable import humanbytes
from Thunder.utils.logger import logger
from Thunder.utils.messages import MSG_BUTTON_GET_HELP, MSG_DC_UNKNOWN, MSG_DC_USER_INFO, MSG_NEW_USER
from Thunder.utils.shortener import shorten
from Thunder.vars import Var


def quote_media_name(file_name: str) -> str:
    raw = str(file_name).replace("/", "_")
    if raw in (".", ".."):
        return "%2E" * len(raw)
    return quote(raw, safe="")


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
    encoded_name = quote_media_name(media_name)
    return await _build_links(
        download_path=f"/f/{public_hash}/{encoded_name}",
        stream_path=f"/watch/f/{public_hash}/{encoded_name}",
        media_name=media_name,
        media_size=media_size,
        shortener=shortener
    )



async def notify_own(cli: Client, txt: str):
    o_ids = Var.OWNER_ID if isinstance(Var.OWNER_ID, (list, tuple, set)) else [Var.OWNER_ID]
    targets = [oid for oid in o_ids if oid]

    async def send_with_flood_wait(chat_id: int):
        await with_flood_retry(
            lambda: cli.send_message(chat_id=chat_id, text=txt),
            max_wait=DEFAULT_MAX_FLOOD_WAIT_SECONDS,
        )

    tasks = [send_with_flood_wait(oid) for oid in targets]
    if hasattr(Var, 'BIN_CHANNEL') and isinstance(Var.BIN_CHANNEL, int) and Var.BIN_CHANNEL != 0:
        tasks.append(send_with_flood_wait(Var.BIN_CHANNEL))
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
        max_wait=DEFAULT_MAX_FLOOD_WAIT_SECONDS,
    )


async def safe_edit_message(message: Message, text: str, *, attempts: int = 2, **kwargs):
    try:
        return await with_flood_retry(
            lambda: message.edit_text(text, **kwargs),
            attempts=attempts,
            max_wait=DEFAULT_MAX_FLOOD_WAIT_SECONDS,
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
            max_wait=DEFAULT_MAX_FLOOD_WAIT_SECONDS,
        )
    except MessageDeleteForbidden:
        logger.debug(f"Failed to delete message {message.id} due to permissions.")
    except Exception as e:
        logger.error(f"Error deleting message {message.id}: {e}", exc_info=True)


async def log_newusr(cli: Client, uid: int, fname: str | None):
    try:
        is_new = await db.add_user(uid)
    except Exception as e:
        logger.error(f"Database error in log_newusr for user {uid}: {e}", exc_info=True)
        return
    if not is_new:
        return
    if hasattr(Var, 'BIN_CHANNEL') and isinstance(Var.BIN_CHANNEL, int) and Var.BIN_CHANNEL != 0:
        try:
            await with_flood_retry(
                lambda: cli.send_message(
                    chat_id=Var.BIN_CHANNEL,
                    text=MSG_NEW_USER.format(first_name=fname or "Unknown", user_id=uid),
                ),
                max_wait=DEFAULT_MAX_FLOOD_WAIT_SECONDS,
            )
        except Exception as e:
            logger.error(f"Telegram error sending new-user alert for user {uid}: {e}", exc_info=True)


async def gen_links(fwd_msg: Message, shortener: bool = True) -> dict[str, str]:
    fid = fwd_msg.id
    m_name_raw = get_fname(fwd_msg)
    m_name = m_name_raw.decode('utf-8', errors='replace') if isinstance(m_name_raw, bytes) else str(m_name_raw)
    m_size_hr = humanbytes(get_fsize(fwd_msg))
    enc_fname = quote_media_name(m_name)
    f_hash = get_hash(fwd_msg)
    return await _build_links(
        download_path=f"/{f_hash}{fid}/{enc_fname}",
        stream_path=f"/watch/{f_hash}{fid}/{enc_fname}",
        media_name=m_name,
        media_size=m_size_hr,
        shortener=shortener
    )


async def gen_dc_txt(usr: User) -> str:
    dc_id_val = usr.dc_id if usr.dc_id is not None else MSG_DC_UNKNOWN
    return MSG_DC_USER_INFO.format(user_name=usr.first_name or 'User', user_id=usr.id, dc_id=dc_id_val)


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
    result = await with_flood_retry(
        lambda: cli.get_users(target),
        max_wait=DEFAULT_MAX_FLOOD_WAIT_SECONDS,
    )
    return result if isinstance(result, User) else None


async def is_admin(cli: Client, chat_id_val: int) -> bool:
    me = cli.me
    if me is None:
        return False
    try:
        member = await with_flood_retry(
            lambda: cli.get_chat_member(chat_id_val, me.id),
            max_wait=DEFAULT_MAX_FLOOD_WAIT_SECONDS,
        )
    except Exception:
        return False
    if member is None:
        return False
    return member.status in [ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER]


async def reply(msg: Message, **kwargs):
    return await with_flood_retry(
        lambda: msg.reply_text(**kwargs, quote=True, disable_web_page_preview=True),
        max_wait=DEFAULT_MAX_FLOOD_WAIT_SECONDS,
    )

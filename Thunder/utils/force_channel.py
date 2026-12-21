"""Blocking force-subscribe: a user must join the configured channel first.

Answers with a join button and a re-check callback when membership is missing.
"""

import time
from collections import OrderedDict

from pyrogram import Client
from pyrogram.enums import ChatMemberStatus
from pyrogram.errors import UserNotParticipant
from pyrogram.types import Chat, InlineKeyboardButton, InlineKeyboardMarkup, Message

from Thunder.utils.flood_wait import DEFAULT_MAX_FLOOD_WAIT_SECONDS, FLOOD_WAIT_ERRORS, with_flood_retry
from Thunder.utils.logger import logger
from Thunder.utils.messages import MSG_COMMUNITY_CHANNEL
from Thunder.vars import Var

_force_link = None
_force_title = None
# Confirmed memberships only; a refusal is always re-checked so a new join counts at once.
MEMBER_CACHE_TTL_SECONDS = 300
MEMBER_CACHE_MAX_ITEMS = 4096
_member_cache: OrderedDict[tuple[int, int], float] = OrderedDict()


def _cached_member(channel_id: int, user_id: int) -> bool:
    key = (channel_id, user_id)
    expires_at = _member_cache.get(key)
    if expires_at is None:
        return False
    if time.monotonic() >= expires_at:
        _member_cache.pop(key, None)
        return False
    _member_cache.move_to_end(key)
    return True


def _remember_member(channel_id: int, user_id: int) -> None:
    key = (channel_id, user_id)
    _member_cache[key] = time.monotonic() + MEMBER_CACHE_TTL_SECONDS
    _member_cache.move_to_end(key)
    while len(_member_cache) > MEMBER_CACHE_MAX_ITEMS:
        _member_cache.popitem(last=False)

async def get_force_info(bot: Client):
    global _force_link, _force_title

    if not Var.FORCE_CHANNEL_ID:
        return None, None

    if _force_link is not None and _force_title is not None:
        return _force_link, _force_title

    channel_id = Var.FORCE_CHANNEL_ID
    try:
        chat = await with_flood_retry(
            lambda: bot.get_chat(channel_id),
            max_wait=DEFAULT_MAX_FLOOD_WAIT_SECONDS,
        )
        if isinstance(chat, Chat):
            _force_link = chat.invite_link or (f"https://t.me/{chat.username}" if chat.username else None)
            _force_title = chat.title or "Channel"
        return _force_link, _force_title
    except Exception as e:
        logger.error(f"Force channel error: {e}", exc_info=True)
        return None, None


async def _reply_join_prompt(client: Client, message: Message) -> None:
    try:
        link, title = await get_force_info(client)
        if link and title:
            await with_flood_retry(
                lambda: message.reply_text(
                    MSG_COMMUNITY_CHANNEL.format(channel_title=title),
                    reply_markup=InlineKeyboardMarkup([[
                        InlineKeyboardButton("Join", url=link)
                    ]]),
                ),
                max_wait=DEFAULT_MAX_FLOOD_WAIT_SECONDS,
            )
        else:
            await with_flood_retry(
                lambda: message.reply_text("You must join the channel to use this bot."),
                max_wait=DEFAULT_MAX_FLOOD_WAIT_SECONDS,
            )
    except Exception as reply_error:
        logger.error(f"Failed to send force-channel prompt: {reply_error}", exc_info=True)


async def force_channel_check(client: Client, message: Message):
    if not Var.FORCE_CHANNEL_ID:
        return True

    if message.from_user is None:
        return True

    channel_id = Var.FORCE_CHANNEL_ID
    user_id = message.from_user.id
    if _cached_member(channel_id, user_id):
        return True
    try:
        member = await with_flood_retry(
            lambda: client.get_chat_member(channel_id, user_id),
            attempts=2,
            max_wait=DEFAULT_MAX_FLOOD_WAIT_SECONDS,
        )
        if member is None:
            logger.error(
                f"Failed to get chat member for {user_id} "
                f"in force channel {channel_id} after retries."
            )
            return False
        status = getattr(member, "status", None)
        if status in (ChatMemberStatus.LEFT, ChatMemberStatus.BANNED) or (
            status == ChatMemberStatus.RESTRICTED and getattr(member, "is_member", True) is False
        ):
            await _reply_join_prompt(client, message)
            return False
        _remember_member(channel_id, user_id)
        return True
    except UserNotParticipant:
        await _reply_join_prompt(client, message)
        return False
    except FLOOD_WAIT_ERRORS as e:
        logger.warning(f"Force channel check rate-limited for {user_id}: {e}")
        try:
            await with_flood_retry(
                lambda: message.reply_text(
                    "Unable to verify channel membership right now due to rate limits. Please try again shortly."
                ),
                max_wait=DEFAULT_MAX_FLOOD_WAIT_SECONDS,
            )
        except Exception as reply_error:
            logger.error(f"Failed to send force-channel error reply: {reply_error}", exc_info=True)
        return False
    except Exception as e:
        logger.error(f"Error checking force channel: {e}", exc_info=True)
        try:
            await with_flood_retry(
                lambda: message.reply_text(
                    "An unexpected error occurred while checking channel membership. Please try again."
                ),
                max_wait=DEFAULT_MAX_FLOOD_WAIT_SECONDS,
            )
        except Exception as reply_error:
            logger.error(f"Failed to send force-channel error reply: {reply_error}", exc_info=True)
        return False

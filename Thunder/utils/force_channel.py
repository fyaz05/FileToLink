"""Blocking force-subscribe: a user must join the configured channel first.

Answers with a join button and a re-check callback when membership is missing.
"""


from pyrogram import Client
from pyrogram.errors import UserNotParticipant
from pyrogram.types import Chat, InlineKeyboardButton, InlineKeyboardMarkup, Message

from Thunder.utils.flood_wait import FLOOD_WAIT_ERRORS, flood_wait_seconds, sleep_flood_wait, with_flood_retry
from Thunder.utils.logger import logger
from Thunder.utils.messages import MSG_COMMUNITY_CHANNEL
from Thunder.vars import Var

_force_link = None
_force_title = None

async def get_force_info(bot: Client):
    global _force_link, _force_title

    if not Var.FORCE_CHANNEL_ID:
        return None, None

    if _force_link is not None and _force_title is not None:
        return _force_link, _force_title

    channel_id = Var.FORCE_CHANNEL_ID
    try:
        chat = await with_flood_retry(lambda: bot.get_chat(channel_id))
        if isinstance(chat, Chat):
            _force_link = chat.invite_link or (f"https://t.me/{chat.username}" if chat.username else None)
            _force_title = chat.title or "Channel"
        return _force_link, _force_title
    except Exception as e:
        logger.error(f"Force channel error: {e}", exc_info=True)
        return None, None

async def force_channel_check(client: Client, message: Message):
    if not Var.FORCE_CHANNEL_ID:
        return True

    if message.from_user is None:
        return True

    try:
        # Wait out consecutive FloodWaits instead of failing membership verification.
        while True:
            try:
                member = await client.get_chat_member(Var.FORCE_CHANNEL_ID, message.from_user.id)
                if member is None:
                    logger.error(
                        f"Failed to get chat member for {message.from_user.id} "
                        f"in force channel {Var.FORCE_CHANNEL_ID} after retries."
                    )
                    return False
                return True
            except FLOOD_WAIT_ERRORS as e:
                wait = flood_wait_seconds(e)
                logger.debug(f"{type(e).__name__} in force_channel_check, sleeping for {wait}s")
                await sleep_flood_wait(e, seconds=wait)
    except UserNotParticipant:
        link, title = await get_force_info(client)
        if link and title:
            await with_flood_retry(lambda: message.reply_text(
                MSG_COMMUNITY_CHANNEL.format(channel_title=title),
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("Join", url=link)
                ]])
            ))
        else:
            await with_flood_retry(lambda: message.reply_text("You must join the channel to use this bot."))
        return False
    except Exception as e:
        logger.error(f"Error checking force channel: {e}", exc_info=True)
        await with_flood_retry(lambda: message.reply_text(
            "An unexpected error occurred while checking channel membership. Please try again."))
        return False

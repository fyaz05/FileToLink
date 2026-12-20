"""Owner-only mass messaging, with per-recipient retry and progress reporting.

Sends to users in batches, tolerates FloodWait, and drops recipients Telegram
says can no longer be reached.
"""

import asyncio
import inspect
import secrets
import time
from functools import partial

from pyrogram.client import Client
from pyrogram.enums import ParseMode
from pyrogram.errors import (
    ChannelInvalid,
    ChatWriteForbidden,
    InputUserDeactivated,
    PeerIdInvalid,
    UserDeactivated,
    UserIsBlocked,
)
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

from Thunder.utils.database import db
from Thunder.utils.flood_wait import (
    DEFAULT_MAX_FLOOD_WAIT_SECONDS,
    FLOOD_WAIT_ERRORS,
    flood_wait_seconds,
    with_flood_retry,
)
from Thunder.utils.logger import logger
from Thunder.utils.messages import (
    MSG_BROADCAST_COMPLETE,
    MSG_BROADCAST_START,
    MSG_BUTTON_CANCEL_BROADCAST,
    MSG_INVALID_BROADCAST_CMD,
)
from Thunder.utils.time_format import get_readable_time

broadcast_ids = {}
_background_tasks: set[asyncio.Task[None]] = set()
_UNREACHABLE_REASONS: dict[type[Exception], tuple[str, str]] = {
    ChannelInvalid: ("Channel", "invalid channel"),
    InputUserDeactivated: ("User", "deactivated account"),
    UserIsBlocked: ("User", "blocked the bot"),
    UserDeactivated: ("User", "deactivated account"),
    PeerIdInvalid: ("Recipient", "invalid ID"),
    ChatWriteForbidden: ("Chat", "write forbidden"),
}


async def drain_broadcast_tasks() -> None:
    """Cancel any active broadcast tasks before tearing down clients or DB."""
    tasks = [task for task in _background_tasks if not task.done()]
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)

async def broadcast_message(client: Client, message: Message, mode: str = "all"):
    reply_to_message = message.reply_to_message
    if not reply_to_message:
        try:
            await with_flood_retry(lambda: message.reply_text(MSG_INVALID_BROADCAST_CMD))
        except Exception as e:
            logger.error(f"Error sending invalid broadcast message: {e}", exc_info=True)
        return

    broadcast_id = secrets.token_hex(6)
    stats = {"total": 0, "success": 0, "failed": 0, "deleted": 0, "cancelled": False}
    broadcast_ids[broadcast_id] = stats

    try:
        try:
            status_msg = await with_flood_retry(
                lambda: message.reply_text(
                    MSG_BROADCAST_START,
                    reply_markup=InlineKeyboardMarkup([[
                        InlineKeyboardButton(MSG_BUTTON_CANCEL_BROADCAST, callback_data=f"cancel_{broadcast_id}")
                    ]]),
                ),
                max_wait=DEFAULT_MAX_FLOOD_WAIT_SECONDS,
            )
        except Exception as e:
            logger.error(f"Error starting broadcast: {e}", exc_info=True)
            broadcast_ids.pop(broadcast_id, None)
            return

        start_time = time.monotonic()

        try:
            auth_ids = None
            if mode == "regular":
                auth_ids = await db.get_authorized_user_ids()
                stats["total"] = await db.get_regular_users_count(auth_ids=auth_ids)
            elif mode == "authorized":
                stats["total"] = await db.get_authorized_users_count()
            else:
                stats["total"] = await db.total_users_count()

            if stats["total"] == 0:
                try:
                    await with_flood_retry(
                        lambda: status_msg.edit_text(f"ℹ️ **No users found for broadcast mode:** `{mode}`"),
                        max_wait=DEFAULT_MAX_FLOOD_WAIT_SECONDS,
                    )
                except Exception:
                    pass
                broadcast_ids.pop(broadcast_id, None)
                return

            if mode == "regular":
                cursor = await db.get_regular_users_cursor(auth_ids=auth_ids)
            elif mode == "authorized":
                cursor = await db.get_authorized_users_cursor()
            else:
                cursor = await db.get_all_users()
        except Exception as e:
            logger.error(f"Error getting user cursor for mode '{mode}': {e}", exc_info=True)
            try:
                await with_flood_retry(
                    lambda: status_msg.edit_text(
                        f"❌ **Broadcast Failed:** Unable to fetch users for mode '{mode}'."
                    ),
                    max_wait=DEFAULT_MAX_FLOOD_WAIT_SECONDS,
                )
            except Exception:
                pass
            broadcast_ids.pop(broadcast_id, None)
            return
    except BaseException:
        broadcast_ids.pop(broadcast_id, None)
        raise

    async def do_broadcast():
        try:
            async for user in cursor:
                if stats["cancelled"]:
                    break

                user_id = user.get('id') or user.get('user_id')
                if not user_id:
                    logger.warning("Skipping broadcast recipient with no ID")
                    continue

                try:
                    await with_flood_retry(
                        partial(reply_to_message.copy, user_id),
                        attempts=3,
                        max_wait=DEFAULT_MAX_FLOOD_WAIT_SECONDS,
                    )
                    stats["success"] += 1
                except FLOOD_WAIT_ERRORS as e:
                    logger.warning(
                        f"Telegram flood persisted for user {user_id} after 3 attempts, "
                        f"last wait: {flood_wait_seconds(e)}s")
                    stats["failed"] += 1

                except (
                    UserDeactivated,
                    UserIsBlocked,
                    PeerIdInvalid,
                    ChatWriteForbidden,
                    ChannelInvalid,
                    InputUserDeactivated,
                ) as e:
                    recipient_type, reason = _UNREACHABLE_REASONS.get(
                        type(e),
                        ("Recipient", f"error: {type(e).__name__}"),
                    )
                    try:
                        if mode == "authorized":
                            is_authorized = True
                        else:
                            is_authorized = await db.is_user_authorized_strict(user_id)
                        if not is_authorized:
                            await db.delete_user(user_id)
                            stats["deleted"] += 1
                            logger.warning(f"{recipient_type} {user_id} removed due to {reason}")
                        else:
                            stats["failed"] += 1
                            logger.warning(f"Authorized {recipient_type.lower()} {user_id} unreachable due to {reason}")
                    except Exception as db_err:
                        logger.error(f"Error handling unreachable user {user_id}: {db_err}", exc_info=True)
                        stats["failed"] += 1

                except Exception as e:
                    logger.error(f"Error copying message to user {user_id}: {e}", exc_info=True)
                    stats["failed"] += 1

            try:
                await with_flood_retry(
                    lambda: status_msg.delete(),
                    max_wait=DEFAULT_MAX_FLOOD_WAIT_SECONDS,
                )
            except Exception as e:
                logger.debug(f"Could not delete status message: {e}")

            completion_msg = MSG_BROADCAST_COMPLETE.format(
                elapsed_time=get_readable_time(int(time.monotonic() - start_time)),
                total_users=stats["total"],
                successes=stats["success"],
                failures=stats["failed"],
                deleted_accounts=stats["deleted"]
            )

            if stats["cancelled"]:
                completion_msg = "🛑 **Broadcast Cancelled**\n\n" + completion_msg

            try:
                await with_flood_retry(
                    lambda: message.reply_text(completion_msg, parse_mode=ParseMode.MARKDOWN),
                    max_wait=DEFAULT_MAX_FLOOD_WAIT_SECONDS,
                )
            except Exception as e:
                logger.error(f"Failed to send broadcast completion message: {e}", exc_info=True)
        except Exception as e:
            logger.error(f"Broadcast {broadcast_id} aborted unexpectedly: {e}", exc_info=True)
            try:
                await with_flood_retry(
                    lambda: status_msg.edit_text(
                        f"❌ **Broadcast Failed:** Unexpected error for mode '{mode}'."
                    ),
                    max_wait=DEFAULT_MAX_FLOOD_WAIT_SECONDS,
                )
            except Exception:
                pass
        finally:
            broadcast_ids.pop(broadcast_id, None)
            close = getattr(cursor, "close", None)
            if callable(close):
                try:
                    result = close()
                    if inspect.isawaitable(result):
                        await result
                except Exception:
                    pass

    task = asyncio.create_task(do_broadcast())
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)

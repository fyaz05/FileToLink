"""Owner-only mass messaging, with per-recipient retry and progress reporting.

Sends to a few users at a time, tolerates FloodWait, and drops recipients Telegram
says are gone.
"""

import asyncio
import secrets
import time
from functools import partial
from typing import Any

from pyrogram.client import Client
from pyrogram.enums import ParseMode
from pyrogram.errors import (
    InputUserDeactivated,
    PeerIdInvalid,
    UserIsBlocked,
)
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

from Thunder.utils.database import db
from Thunder.utils.flood_wait import (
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
# Proof that the user is gone. PeerIdInvalid is not: a bot with a new session may not know the user yet.
# UserDeactivated is not either: it reports the bot's own account.
_GONE_ERRORS = (InputUserDeactivated, UserIsBlocked)
# Telegram allows about 30 messages per second.
SEND_INTERVAL_SECONDS = 0.04
MAX_CONCURRENT_SENDS = 8


async def drain_broadcast_tasks() -> None:
    """Cancel any active broadcast tasks before tearing down clients or DB."""
    tasks = [task for task in _background_tasks if not task.done()]
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


async def _edit_status(status_msg: Message, text: str) -> None:
    try:
        await with_flood_retry(lambda: status_msg.edit_text(text))
    except Exception as e:
        logger.debug(f"Could not edit the broadcast status: {e}")


async def _open_recipients(mode: str) -> tuple[int, Any]:
    """Return the recipient count and, unless it is zero, a cursor over them."""
    if mode == "regular":
        auth_ids = await db.get_authorized_user_ids()
        total = await db.get_regular_users_count(auth_ids=auth_ids)
        return total, await db.get_regular_users_cursor(auth_ids=auth_ids) if total else None
    if mode == "authorized":
        total = await db.get_authorized_users_count()
        return total, await db.get_authorized_users_cursor() if total else None
    total = await db.total_users_count()
    return total, await db.get_all_users() if total else None


async def _remove_gone_user(user_id: int, mode: str, reason: str) -> bool:
    """Delete a user who can no longer be reached; authorized users are kept."""
    try:
        if mode == "authorized" or await db.is_user_authorized_strict(user_id):
            logger.warning(f"Authorized user {user_id} unreachable: {reason}")
            return False
        await db.delete_user(user_id)
        logger.warning(f"User {user_id} removed: {reason}")
        return True
    except Exception as e:
        logger.error(f"Error handling unreachable user {user_id}: {e}", exc_info=True)
        return False


async def _send_to_user(source: Message, user_id: int, mode: str, stats: dict[str, Any]) -> None:
    try:
        await with_flood_retry(partial(source.copy, user_id), attempts=3)
        stats["success"] += 1
    except _GONE_ERRORS as e:
        removed = await _remove_gone_user(user_id, mode, type(e).__name__)
        stats["deleted" if removed else "failed"] += 1
    except FLOOD_WAIT_ERRORS as e:
        logger.warning(f"Broadcast to {user_id} stopped by a {flood_wait_seconds(e)}s flood wait")
        stats["failed"] += 1
    except PeerIdInvalid:
        logger.warning(f"Broadcast could not resolve user {user_id}; keeping them")
        stats["failed"] += 1
    except Exception as e:
        logger.error(f"Error copying message to user {user_id}: {e}", exc_info=True)
        stats["failed"] += 1


async def _send_to_all(source: Message, cursor: Any, mode: str, stats: dict[str, Any]) -> None:
    slots = asyncio.Semaphore(MAX_CONCURRENT_SENDS)

    async def send(user_id: int) -> None:
        try:
            await _send_to_user(source, user_id, mode, stats)
        finally:
            slots.release()

    cursor_error: Exception | None = None
    async with asyncio.TaskGroup() as sends:
        try:
            async for user in cursor:
                user_id = user.get('id') or user.get('user_id')
                if not user_id:
                    logger.warning("Skipping broadcast recipient with no ID")
                    continue
                await slots.acquire()
                if stats["cancelled"]:
                    slots.release()
                    break
                sends.create_task(send(user_id))
                await asyncio.sleep(SEND_INTERVAL_SECONDS)
        except Exception as e:
            # Raised inside the group it would cancel the sends in progress.
            cursor_error = e
    if cursor_error is not None:
        raise cursor_error


async def _run_broadcast(
    message: Message, source: Message, status_msg: Message, cursor: Any, mode: str, stats: dict[str, Any]
) -> None:
    start_time = time.monotonic()
    try:
        async with cursor:
            await _send_to_all(source, cursor, mode, stats)
        try:
            await with_flood_retry(lambda: status_msg.delete())
        except Exception as e:
            logger.debug(f"Could not delete status message: {e}")

        text = MSG_BROADCAST_COMPLETE.format(
            elapsed_time=get_readable_time(int(time.monotonic() - start_time)),
            total_users=stats["total"],
            successes=stats["success"],
            failures=stats["failed"],
            deleted_accounts=stats["deleted"]
        )
        if stats["cancelled"]:
            text = f"🛑 **Broadcast Cancelled**\n\n{text}"
        try:
            await with_flood_retry(lambda: message.reply_text(text, parse_mode=ParseMode.MARKDOWN))
        except Exception as e:
            logger.error(f"Failed to send broadcast completion message: {e}", exc_info=True)
    except Exception as e:
        logger.error(f"Broadcast aborted unexpectedly: {e}", exc_info=True)
        await _edit_status(
            status_msg, f"❌ **Broadcast Failed:** Unexpected error after {stats['success']} deliveries.")


async def broadcast_message(client: Client, message: Message, mode: str = "all"):
    source = message.reply_to_message
    if not source:
        try:
            await with_flood_retry(lambda: message.reply_text(MSG_INVALID_BROADCAST_CMD))
        except Exception as e:
            logger.error(f"Error sending invalid broadcast message: {e}", exc_info=True)
        return

    broadcast_id = secrets.token_hex(6)
    stats: dict[str, Any] = {"total": 0, "success": 0, "failed": 0, "deleted": 0, "cancelled": False}
    broadcast_ids[broadcast_id] = stats
    started = False
    try:
        try:
            status_msg = await with_flood_retry(
                lambda: message.reply_text(
                    MSG_BROADCAST_START,
                    reply_markup=InlineKeyboardMarkup([[
                        InlineKeyboardButton(MSG_BUTTON_CANCEL_BROADCAST, callback_data=f"cancel_{broadcast_id}")
                    ]]),
                )
            )
        except Exception as e:
            logger.error(f"Error starting broadcast: {e}", exc_info=True)
            return
        try:
            stats["total"], cursor = await _open_recipients(mode)
        except Exception as e:
            logger.error(f"Error getting user cursor for mode '{mode}': {e}", exc_info=True)
            await _edit_status(status_msg, f"❌ **Broadcast Failed:** Unable to fetch users for mode '{mode}'.")
            return
        if stats["total"] == 0:
            await _edit_status(status_msg, f"ℹ️ **No users found for broadcast mode:** `{mode}`")
            return

        task = asyncio.create_task(_run_broadcast(message, source, status_msg, cursor, mode, stats))
        started = True
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)
        task.add_done_callback(lambda _task: broadcast_ids.pop(broadcast_id, None))
    finally:
        if not started:
            broadcast_ids.pop(broadcast_id, None)

"""Two-tier request queues: owners bypass, authorized users get priority.

Counts per-user and global requests inside a sliding window and re-queues a
request that arrives over the limit instead of rejecting it.
"""

import asyncio
import contextlib
import math
import time
from collections import OrderedDict, deque
from collections.abc import Callable

from pyrogram import Client
from pyrogram.errors import RPCError
from pyrogram.types import Message

from Thunder.utils.bot_utils import safe_edit_message
from Thunder.utils.database import db
from Thunder.utils.flood_wait import (
    DEFAULT_MAX_FLOOD_WAIT_SECONDS,
    FLOOD_WAIT_ERRORS,
    flood_wait_seconds,
    sleep_flood_wait,
    with_flood_retry,
)
from Thunder.utils.logger import logger
from Thunder.utils.messages import (
    MSG_RATE_LIMIT_QUEUE_FULL,
    MSG_RATE_LIMIT_QUEUE_PRIORITY,
    MSG_RATE_LIMIT_QUEUE_REGULAR,
    MSG_RATE_LIMIT_USER_QUEUE_FULL,
)
from Thunder.vars import Var

QUEUE_RECHECK_SECONDS = 0.5


class QueueFullError(Exception):
    pass


class UserQueueFullError(QueueFullError):
    pass


class RateLimiter:
    def __init__(self):
        self.request_queue: deque = deque()
        self.priority_queue: deque = deque()
        self.user_queue_counts: dict[int, int] = {}

        self.request_event: asyncio.Event = asyncio.Event()
        self.request_lock: asyncio.Lock = asyncio.Lock()

        self.user_requests: OrderedDict[int, deque] = OrderedDict()
        self.global_requests: deque = deque()

        self.processing_times: deque = deque(maxlen=100)
        self.file_processing_times: dict[str, deque] = {}
        self.average_processing_time: float = 1.0

        self.auth_cache: dict[int, tuple[bool, float]] = {}
        self._auth_invalidation_gen: int = 0
        self.auth_cache_ttl_seconds: int = 300
        self.max_auth_cache_size: int = 4096
        self.max_tracked_keys: int = 8192

        self._initialization_error = False
        self._shutdown = False
        self._load_configuration()

    def invalidate_auth_cache(self, user_id: int | None = None) -> None:
        self._auth_invalidation_gen += 1
        if user_id is None:
            self.auth_cache.clear()
        else:
            self.auth_cache.pop(user_id, None)

    @property
    def is_shutdown(self) -> bool:
        return self._shutdown

    def _load_configuration(self):
        try:
            self.max_requests_per_period = Var.MAX_FILES_PER_PERIOD
            self.rate_limit_period_seconds = Var.RATE_LIMIT_PERIOD_MINUTES * 60
            self.max_queue_size = Var.MAX_QUEUE_SIZE
            self.max_queue_per_user = Var.MAX_QUEUE_PER_USER
            self.enabled = Var.RATE_LIMIT_ENABLED
            self.global_rate_limit_enabled = Var.GLOBAL_RATE_LIMIT
            self.max_global_requests_per_minute = Var.MAX_GLOBAL_REQUESTS_PER_MINUTE

            if not self._validate_configuration():
                logger.warning("Rate limiter disabled due to invalid configuration.")
                self.enabled = False
            else:
                logger.debug(f"Rate limiter initialized: enabled={self.enabled}, "
                             f"max_requests={self.max_requests_per_period}, "
                             f"period={self.rate_limit_period_seconds}s, "
                             f"queue_size={self.max_queue_size}, "
                             f"queue_per_user={self.user_queue_limit}, "
                             f"global_enabled={self.global_rate_limit_enabled}, "
                             f"max_global_requests={self.max_global_requests_per_minute}")
        except Exception as e:
            logger.critical(f"Critical error initializing rate limiter, using safe defaults: {e}", exc_info=True)
            self.max_requests_per_period = 5
            self.rate_limit_period_seconds = 60
            self.max_queue_size = 100
            self.max_queue_per_user = 10
            self.enabled = False
            self.global_rate_limit_enabled = False
            self.max_global_requests_per_minute = 60
            self._initialization_error = True

    def _validate_configuration(self) -> bool:
        is_valid = True
        if self.max_requests_per_period <= 0:
            logger.error("Invalid MAX_FILES_PER_PERIOD: must be > 0.")
            is_valid = False
        if self.rate_limit_period_seconds <= 0:
            logger.error("Invalid RATE_LIMIT_PERIOD_MINUTES: must be > 0.")
            is_valid = False
        if self.max_queue_size <= 0:
            logger.error("Invalid MAX_QUEUE_SIZE: must be > 0.")
            is_valid = False
        if self.global_rate_limit_enabled and self.max_global_requests_per_minute <= 0:
            logger.error("Invalid MAX_GLOBAL_REQUESTS_PER_MINUTE: must be > 0 when global rate limit is enabled.")
            is_valid = False
        return is_valid

    @property
    def user_queue_limit(self) -> int:
        """Leaves at least one queue place for other users."""
        return min(self.max_queue_per_user, max(1, self.max_queue_size - 1))

    def at_user_queue_limit(self, user_id: int) -> bool:
        # Channel posts (negative IDs) are exempt: rejecting one silently loses its links.
        return user_id > 0 and self.user_queue_counts.get(user_id, 0) >= self.user_queue_limit

    def is_owner(self, user_id: int) -> bool:
        return user_id == Var.OWNER_ID

    async def lookup_authorized(self, user_id: int) -> bool:
        """Cached authorized-user lookup; database errors propagate."""
        current_time = time.time()
        if user_id in self.auth_cache:
            is_auth, timestamp = self.auth_cache[user_id]
            if current_time - timestamp < self.auth_cache_ttl_seconds:
                self.auth_cache[user_id] = self.auth_cache.pop(user_id)
                return is_auth
            self.auth_cache.pop(user_id, None)

        gen = self._auth_invalidation_gen
        authorized_user = await db.authorized_users_col.find_one({"user_id": user_id}, {"_id": 1})
        is_auth = bool(authorized_user)
        if self._auth_invalidation_gen == gen:
            self._store_auth_cache(user_id, is_auth, current_time)
        return is_auth

    async def is_authorized_user(self, user_id: int) -> bool:
        try:
            return await self.lookup_authorized(user_id)
        except Exception as e:
            logger.error(f"Database error checking authorized user {user_id}: {e}")
            return False

    def _store_auth_cache(self, user_id: int, is_auth: bool, now: float) -> None:
        self.auth_cache.pop(user_id, None)
        if self.max_auth_cache_size <= 0:
            return
        if len(self.auth_cache) >= self.max_auth_cache_size:
            cutoff = now - self.auth_cache_ttl_seconds
            expired = [uid for uid, (_flag, ts) in self.auth_cache.items() if ts <= cutoff]
            for uid in expired:
                self.auth_cache.pop(uid, None)
            while len(self.auth_cache) >= self.max_auth_cache_size:
                self.auth_cache.pop(next(iter(self.auth_cache)))
        self.auth_cache[user_id] = (is_auth, now)

    async def get_user_priority(self, user_id: int) -> str:
        if self.is_owner(user_id):
            return 'owner'
        if await self.is_authorized_user(user_id):
            return 'authorized'
        return 'regular'

    def _can_track(self, user_id: int) -> bool:
        return (self.max_tracked_keys <= 0 or user_id in self.user_requests
                or len(self.user_requests) < self.max_tracked_keys)

    def _drop_stale_users(self, current_time: float) -> None:
        cutoff = current_time - self.rate_limit_period_seconds
        for uid in [uid for uid, ts in self.user_requests.items() if not ts or ts[-1] <= cutoff]:
            del self.user_requests[uid]

    def _within_limits(self, user_id: int, current_time: float) -> bool:
        """Prune expired timestamps and test the windows without recording a request."""
        if self.global_rate_limit_enabled:
            while self.global_requests and self.global_requests[0] <= current_time - 60:
                self.global_requests.popleft()
            if len(self.global_requests) >= self.max_global_requests_per_minute:
                return False

        user_timestamps = self.user_requests.get(user_id)
        if user_timestamps:
            while user_timestamps and user_timestamps[0] <= current_time - self.rate_limit_period_seconds:
                user_timestamps.popleft()
            if not user_timestamps:
                self.user_requests.pop(user_id, None)
            elif len(user_timestamps) >= self.max_requests_per_period:
                return False
        return True

    async def check_limits(self, user_id: int, record: bool = True) -> bool:
        if not self.enabled or self._initialization_error or self.is_owner(user_id):
            return True

        current_time = time.time()
        if not self._within_limits(user_id, current_time):
            return False

        if record:
            if self.max_tracked_keys > 0:
                if not self._can_track(user_id):
                    self._drop_stale_users(current_time)
                    if not self._can_track(user_id):
                        return False
                self.user_requests.setdefault(user_id, deque()).append(current_time)
                self.user_requests.move_to_end(user_id)
            if self.global_rate_limit_enabled:
                self.global_requests.append(current_time)
        return True

    def charge_extra_files(self, user_id: int, count: int) -> None:
        """Count a batch's files beyond the first, which check_limits() already recorded.

        Each takes the user's next free slot, so later requests wait until the batch is paid off.
        """
        if (not self.enabled or self._initialization_error or self.is_owner(user_id)
                or self.max_tracked_keys <= 0):
            return
        now = time.time()
        limit = self.max_requests_per_period
        timestamps = self.user_requests.setdefault(user_id, deque())
        for _ in range(count):
            slot = timestamps[-limit] + self.rate_limit_period_seconds if len(timestamps) >= limit else now
            timestamps.append(max(now, slot))

    def _pop_next_eligible(self) -> tuple[dict, str] | None:
        """Remove the first queued request whose user is within limits, priority queue first.

        Call with request_lock held; nothing here awaits.
        """
        unlimited = not self.enabled or self._initialization_error
        now = time.time()
        if len(self.user_requests) >= self.max_tracked_keys:
            # Once per pass: a scan per queued request would block the event loop.
            self._drop_stale_users(now)
        for queue, queue_type in ((self.priority_queue, "priority"), (self.request_queue, "regular")):
            for index, request_data in enumerate(queue):
                user_id = request_data["user_id"]
                if unlimited or self.is_owner(user_id) or (
                        self._within_limits(user_id, now) and self._can_track(user_id)):
                    del queue[index]
                    return request_data, queue_type
        return None

    async def _requeue_request(self, request_data: dict, queue_type: str) -> bool:
        async with self.request_lock:
            if self._shutdown:
                return False
            if queue_type == "priority":
                self.priority_queue.appendleft(request_data)
            else:
                self.request_queue.appendleft(request_data)
            self.request_event.set()
        logger.debug(f"Re-queued request for user {request_data['user_id']} to {queue_type} queue.")
        return True

    async def add_to_queue(self, func: Callable, user_id: int, file_identifier: str | None = None, *args, **kwargs):
        if self.is_shutdown:
            raise RuntimeError("rate limiter is shut down")
        if not self.enabled:
            await func(*args, **kwargs)
            return

        request_data = {
            'func': func, 'user_id': user_id, 'args': args, 'kwargs': kwargs,
            'timestamp': time.time(), 'user_priority': await self.get_user_priority(user_id),
            'file_identifier': file_identifier
        }

        async with self.request_lock:
            if self.is_shutdown:
                raise RuntimeError("rate limiter is shut down")
            if self.at_user_queue_limit(user_id):
                raise UserQueueFullError("User queue limit reached")
            total_queued = len(self.request_queue) + len(self.priority_queue)
            if total_queued >= self.max_queue_size:
                raise QueueFullError("Queue is full")

            if request_data['user_priority'] == 'authorized':
                self.priority_queue.append(request_data)
                queue_name = "priority"
            else:
                self.request_queue.append(request_data)
                queue_name = "regular"

            self.user_queue_counts[user_id] = self.user_queue_counts.get(user_id, 0) + 1
            logger.debug(f"Added request for user {user_id} to {queue_name} queue. Total queued: {total_queued + 1}")
            self.request_event.set()

    async def request_executor(self):
        logger.debug("Request executor started.")
        while not self._shutdown:
            try:
                await self.request_event.wait()

                async with self.request_lock:
                    if not self.priority_queue and not self.request_queue:
                        self.request_event.clear()
                        continue
                    picked = self._pop_next_eligible()
                    if picked is None:
                        # Everyone queued is still over a limit; wake on a new request or recheck soon.
                        self.request_event.clear()
                if picked is None:
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(self.request_event.wait(), QUEUE_RECHECK_SECONDS)
                    self.request_event.set()
                    continue
                request_data, queue_type = picked

                user_id = request_data['user_id']
                requeued = False
                if not self.is_owner(user_id) and not await self.check_limits(user_id, record=True):
                    if not self._shutdown:
                        await self._requeue_request(request_data, queue_type)
                        await asyncio.sleep(0.5)
                    continue

                if self._shutdown:
                    continue
                logger.debug(f"Processing request for user {user_id} from {queue_type} queue.")
                start_time = time.monotonic()
                try:
                    await request_data['func'](*request_data['args'], **request_data['kwargs'])
                    processing_time = time.monotonic() - start_time
                    self.processing_times.append(processing_time)
                    if self.processing_times:
                        self.average_processing_time = sum(self.processing_times) / len(self.processing_times)

                    file_identifier = request_data.get('file_identifier')
                    if file_identifier and self.max_tracked_keys > 0:
                        if (
                            file_identifier not in self.file_processing_times
                            and len(self.file_processing_times) >= self.max_tracked_keys
                        ):
                            self.file_processing_times.pop(next(iter(self.file_processing_times)))
                        file_times = self.file_processing_times.setdefault(file_identifier, deque(maxlen=100))
                        file_times.append(processing_time)

                except FLOOD_WAIT_ERRORS as e:
                    if not self._shutdown:
                        wait = flood_wait_seconds(e)
                        flood_retries = request_data.get('_flood_retries', 0)
                        if flood_retries >= 3:
                            logger.warning(
                                f"{type(e).__name__} for user {user_id} persisted after "
                                f"{flood_retries} retries; dropping queued request.")
                            await self._notify_dropped_request(request_data, user_id)
                        elif wait > DEFAULT_MAX_FLOOD_WAIT_SECONDS:
                            logger.warning(
                                f"{type(e).__name__} for user {user_id} requested {wait}s "
                                f"(exceeds {DEFAULT_MAX_FLOOD_WAIT_SECONDS:.0f}s cap); "
                                "dropping queued request.")
                            await self._notify_dropped_request(request_data, user_id)
                        else:
                            request_data['_flood_retries'] = flood_retries + 1
                            logger.warning(
                                f"{type(e).__name__} for user {user_id}, waiting "
                                f"{wait}s before re-queuing.")
                            await sleep_flood_wait(e, seconds=wait)
                            if not self._shutdown:
                                requeued = await self._requeue_request(request_data, queue_type)
                except Exception as e:
                    logger.error(f"Error processing queued request for user {user_id}: {e}", exc_info=True)
                finally:
                    if not requeued:
                        async with self.request_lock:
                            if user_id in self.user_queue_counts:
                                self.user_queue_counts[user_id] -= 1
                                if self.user_queue_counts[user_id] <= 0:
                                    self.user_queue_counts.pop(user_id, None)

            except asyncio.CancelledError:
                logger.debug("Request executor cancelled, shutting down.")
                break
            except Exception as e:
                logger.critical(f"Critical error in request executor: {e}", exc_info=True)
                if self.is_shutdown:
                    break
                await asyncio.sleep(5)

    async def _notify_dropped_request(self, request_data: dict, user_id: int) -> None:
        notification_msg = request_data.get("kwargs", {}).get("notification_msg")
        if notification_msg is None:
            return
        try:
            await with_flood_retry(
                lambda: notification_msg.edit_text(
                    "Request could not be processed due to Telegram rate limits. Please try again later."
                ),
                max_wait=DEFAULT_MAX_FLOOD_WAIT_SECONDS,
            )
        except Exception as notify_err:
            logger.debug(
                f"Could not update queue notification for dropped request (user {user_id}): {notify_err}"
            )

    async def shutdown(self):
        logger.debug("Shutting down rate limiter and clearing queues...")
        self._shutdown = True
        async with self.request_lock:
            self.request_queue.clear()
            self.priority_queue.clear()
            self.user_queue_counts.clear()
            self.request_event.set()
        logger.debug("Rate limiter shutdown requested; in-flight work may finish.")

    def get_queue_status(self) -> dict:
        return {
            'regular_queue_size': len(self.request_queue),
            'priority_queue_size': len(self.priority_queue),
            'total_queued': len(self.request_queue) + len(self.priority_queue),
            'max_queue_size': self.max_queue_size,
            'active_users_in_queue': len(self.user_queue_counts),
            'enabled': self.enabled,
        }

    async def get_user_queue_position(self, user_id: int) -> dict:
        user_priority = await self.get_user_priority(user_id)
        position = -1
        queue_to_search = self.priority_queue if user_priority == 'authorized' else self.request_queue

        for idx, req in enumerate(queue_to_search):
            if req.get('user_id') == user_id:
                position = idx + 1
                break

        effective_position = position
        if user_priority == 'regular' and position > -1:
            effective_position += len(self.priority_queue)

        return {
            'user_priority': user_priority,
            'position_in_own_queue': position if position > -1 else None,
            'effective_position': effective_position if effective_position > -1 else None,
            'priority_queue_size': len(self.priority_queue),
            'regular_queue_size': len(self.request_queue),
            'bypasses_rate_limit': user_priority == 'owner'
        }

    def _get_base_processing_time(self, file_identifier: str | None) -> float:
        if file_identifier and file_identifier in self.file_processing_times:
            file_times = self.file_processing_times[file_identifier]
            if file_times:
                return sum(file_times) / len(file_times)
        return self.average_processing_time

    async def _calculate_queue_wait(self, user_id: int, effective_processing_time: float) -> float:
        pos_info = await self.get_user_queue_position(user_id)
        if pos_info['effective_position']:
            items_ahead = pos_info['effective_position'] - 1
        elif pos_info['user_priority'] == 'authorized':
            items_ahead = pos_info['priority_queue_size']
        else:
            items_ahead = pos_info['priority_queue_size'] + pos_info['regular_queue_size']
        return items_ahead * effective_processing_time

    @staticmethod
    def _rate_limit_wait(timestamps: deque[float], limit: int, window: float, future_time: float) -> float:
        # A batch's files are recorded ahead of time, so the limit-th newest decides, not the oldest.
        if len(timestamps) < limit:
            return 0.0
        return max(0.0, timestamps[-limit] + window - future_time)

    def _calculate_user_rate_limit_wait(self, user_id: int, future_time: float) -> float:
        timestamps = self.user_requests.get(user_id)
        if not timestamps:
            return 0.0
        return self._rate_limit_wait(
            timestamps,
            self.max_requests_per_period,
            self.rate_limit_period_seconds,
            future_time,
        )

    def _calculate_global_rate_limit_wait(self, future_time: float) -> float:
        if not self.global_rate_limit_enabled:
            return 0.0
        return self._rate_limit_wait(
            self.global_requests,
            self.max_global_requests_per_minute,
            60,
            future_time,
        )

    async def estimate_wait_time(self, user_id: int, file_identifier: str | None = None) -> float:
        if self.is_owner(user_id):
            return 0.0

        base_processing_time = self._get_base_processing_time(file_identifier)
        min_time_per_request = (
            self.rate_limit_period_seconds / self.max_requests_per_period
            if self.max_requests_per_period > 0
            else 0
        )
        effective_processing_time = max(base_processing_time, min_time_per_request)

        if self.global_rate_limit_enabled and self.max_global_requests_per_minute > 0:
            min_time_per_global = 60 / self.max_global_requests_per_minute
            effective_processing_time = max(effective_processing_time, min_time_per_global)

        queue_wait = await self._calculate_queue_wait(user_id, effective_processing_time)
        future_time = time.time() + queue_wait

        rate_limit_wait = self._calculate_user_rate_limit_wait(user_id, future_time)
        global_wait = self._calculate_global_rate_limit_wait(future_time)

        return queue_wait + rate_limit_wait + global_wait


rate_limiter = RateLimiter()


async def request_executor():
    await rate_limiter.request_executor()


async def handle_rate_limited_request(bot: Client, message: Message, handler: Callable, *args, **kwargs):
    rl_user_id = kwargs.pop('rl_user_id', None)
    if rl_user_id is not None:
        user_id = rl_user_id
    else:
        user_id = message.from_user.id if message and message.from_user else None
    if not isinstance(user_id, int):
        logger.error(f"Invalid user_id provided for rate limiting: {user_id}")
        return
    if rate_limiter.is_shutdown:
        logger.debug("Ignoring request received during rate limiter shutdown.")
        return

    file_identifier = message.document.file_unique_id if message and message.document else None

    if rate_limiter.is_owner(user_id):
        logger.debug(f"Owner {user_id} bypassing rate limit.")
        await handler(bot, message, *args, **kwargs)
        return

    if await rate_limiter.check_limits(user_id, record=True):
        if rate_limiter.is_shutdown:
            return
        logger.debug(f"User {user_id} within rate limits, executing immediately.")
        await handler(bot, message, *args, **kwargs)
        return

    if rate_limiter.at_user_queue_limit(user_id):
        await send_user_queue_full_message(bot, message)
        return

    is_channel = rl_user_id is not None and rl_user_id < 0

    if not is_channel:
        try:
            user_priority = await rate_limiter.get_user_priority(user_id)
            if rate_limiter.is_shutdown:
                return
            notification_msg = await send_queue_notification(
                bot, message, is_priority=(user_priority == 'authorized'), file_identifier=file_identifier
            )
            kwargs['notification_msg'] = notification_msg
        except Exception as e:
            logger.error(f"Error sending queue notification for user {user_id}: {e}", exc_info=True)

    try:
        await rate_limiter.add_to_queue(handler, user_id, file_identifier, bot, message, *args, **kwargs)
        logger.debug(f"Request for user {user_id} queued.")
    except UserQueueFullError:
        # Reached while the notice was being sent.
        await send_user_queue_full_message(bot, message, kwargs.get('notification_msg'))
    except QueueFullError:
        logger.warning(f"Queue full, request for user {user_id} rejected.")
        if not is_channel:
            await send_queue_full_message(bot, message, file_identifier)
    except RuntimeError:
        if rate_limiter.is_shutdown:
            logger.debug("Ignoring request queued during rate limiter shutdown.")
            return
        raise
    except Exception as e:
        logger.error(f"Error adding request to queue for user {user_id}: {e}", exc_info=True)
        if not is_channel:
            await send_queue_full_message(bot, message, file_identifier)


async def _send_notification(
    bot: Client,
    message: Message,
    template: str,
    file_identifier: str | None,
    **format_kwargs,
):
    try:
        if message.from_user:
            user_id = message.from_user.id
            chat = message.chat
            if chat is None or chat.id is None:
                logger.error(f"Cannot notify user {user_id} for message {message.id}: no chat ID.")
                return None
            chat_id = chat.id
            wait_seconds = await rate_limiter.estimate_wait_time(user_id, file_identifier)
            wait_estimate = max(1, math.ceil(wait_seconds / 60))

            text = template.format(wait_estimate=wait_estimate, s="s" if wait_estimate > 1 else "", **format_kwargs)

            return await with_flood_retry(
                lambda: bot.send_message(
                    chat_id=chat_id,
                    text=text,
                    reply_to_message_id=message.id
                ),
                max_wait=DEFAULT_MAX_FLOOD_WAIT_SECONDS,
            )
        else:
            logger.debug("Skipping notification for channel message (no from_user)")
            return None
    except RPCError as e:
        user_id = message.from_user.id if message.from_user else "channel"
        logger.warning(f"Error sending notification to user {user_id}: {e}")
    except Exception as e:
        logger.error(f"Unexpected error sending notification: {e}", exc_info=True)
    return None


async def send_queue_notification(bot: Client, message: Message, is_priority: bool, file_identifier: str | None):
    if is_priority:
        template = MSG_RATE_LIMIT_QUEUE_PRIORITY
        params = {}
    else:
        template = MSG_RATE_LIMIT_QUEUE_REGULAR
        time_window = rate_limiter.rate_limit_period_seconds // 60
        params = {
            "max_requests": rate_limiter.max_requests_per_period,
            "time_window": time_window,
            "s1": "s" if rate_limiter.max_requests_per_period > 1 else "",
            "s2": "s" if time_window > 1 else ""
        }
    user_id = message.from_user.id if message.from_user else "channel"
    logger.debug(f"Sending {'priority' if is_priority else 'regular'} queue notification to user {user_id}")
    return await _send_notification(bot, message, template, file_identifier, **params)


async def send_queue_full_message(bot: Client, message: Message, file_identifier: str | None):
    user_id = message.from_user.id if message.from_user else "channel"
    logger.debug(f"Sending queue full message to user {user_id}")
    await _send_notification(bot, message, MSG_RATE_LIMIT_QUEUE_FULL, file_identifier)


async def send_user_queue_full_message(bot: Client, message: Message, notification_msg: Message | None = None):
    """Replace the "In Queue" notice, or send a new message if there is none to edit."""
    user_id = message.from_user.id if message.from_user else "channel"
    logger.warning(f"Queue limit reached, request for user {user_id} rejected.")
    limit = rate_limiter.user_queue_limit
    params = {"limit": limit, "s1": "s" if limit > 1 else ""}
    if notification_msg and await safe_edit_message(
            notification_msg, MSG_RATE_LIMIT_USER_QUEUE_FULL.format(**params)):
        return
    await _send_notification(bot, message, MSG_RATE_LIMIT_USER_QUEUE_FULL, None, **params)

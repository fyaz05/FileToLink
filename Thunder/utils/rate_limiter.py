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
from pyrogram.errors import FloodPremiumWait, FloodWait, RPCError
from pyrogram.types import Message

from Thunder.utils.bot_utils import safe_edit_message
from Thunder.utils.database import db
from Thunder.utils.flood_wait import (
    DEFAULT_MAX_FLOOD_WAIT_SECONDS,
    FLOOD_WAIT_ERRORS,
    flood_wait_seconds,
    with_flood_retry,
)
from Thunder.utils.logger import logger
from Thunder.utils.messages import (
    MSG_RATE_LIMIT_QUEUE_FULL,
    MSG_RATE_LIMIT_QUEUE_PRIORITY,
    MSG_RATE_LIMIT_QUEUE_REGULAR,
    MSG_RATE_LIMIT_USER_QUEUE_FULL,
)
from Thunder.utils.ttl_cache import TTLCache
from Thunder.vars import Var

QUEUE_RECHECK_SECONDS = 0.5
MAX_CONCURRENT_REQUESTS = 4
# Requests that never had to queue; more would only wait for the storage channel.
MAX_CONCURRENT_DIRECT_REQUESTS = 8


class QueueFullError(Exception):
    pass


class UserQueueFullError(QueueFullError):
    pass


class RateLimiter:
    def __init__(self):
        self.request_queue: deque = deque()
        self.priority_queue: deque = deque()
        self.user_queue_counts: dict[int, int] = {}
        self._running_users: set[int] = set()

        self.request_event: asyncio.Event = asyncio.Event()
        self.request_lock: asyncio.Lock = asyncio.Lock()

        self.user_requests: OrderedDict[int, deque] = OrderedDict()
        self.global_requests: deque = deque()

        self.processing_times: deque = deque(maxlen=100)

        self.auth_cache: TTLCache[int, bool] = TTLCache(300, 4096)
        self._auth_invalidation_gen: int = 0
        self.max_tracked_keys: int = 8192

        self._initialization_error = False
        self._shutdown = False
        self._load_configuration()

    def invalidate_auth_cache(self, user_id: int | None = None) -> None:
        self._auth_invalidation_gen += 1
        if user_id is None:
            self.auth_cache.clear()
        else:
            self.auth_cache.pop(user_id)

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

    def reserve_place(self, user_id: int) -> bool:
        """Count a request against its user's queue limit before it is queued."""
        if self.at_user_queue_limit(user_id):
            return False
        self.user_queue_counts[user_id] = self.user_queue_counts.get(user_id, 0) + 1
        return True

    def _release_place(self, user_id: int) -> None:
        count = self.user_queue_counts.pop(user_id, 0) - 1
        if count > 0:
            self.user_queue_counts[user_id] = count

    def is_owner(self, user_id: int) -> bool:
        return user_id == Var.OWNER_ID

    async def lookup_authorized(self, user_id: int) -> bool:
        """Cached authorized-user lookup; database errors propagate."""
        cached = self.auth_cache.get(user_id, None)
        if cached is not None:
            return cached
        gen = self._auth_invalidation_gen
        is_auth = bool(await db.authorized_users_col.find_one({"user_id": user_id}, {"_id": 1}))
        if self._auth_invalidation_gen == gen:
            self.auth_cache.set(user_id, is_auth)
        return is_auth

    async def is_authorized_user(self, user_id: int) -> bool:
        try:
            return await self.lookup_authorized(user_id)
        except Exception as e:
            logger.error(f"Database error checking authorized user {user_id}: {e}")
            return False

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
        """Remove the first queued request whose user is idle and within limits, priority queue first.

        Call with request_lock held; nothing here awaits.
        """
        unlimited = not self.enabled or self._initialization_error
        now = time.time()
        if len(self.user_requests) >= self.max_tracked_keys:
            # Once per pass: a scan per queued request would block the event loop.
            self._drop_stale_users(now)
        # A waiting request also holds back its user's later ones, which keeps them in order.
        busy = set(self._running_users)
        for queue, queue_type in ((self.priority_queue, "priority"), (self.request_queue, "regular")):
            for index, request_data in enumerate(queue):
                user_id = request_data["user_id"]
                if user_id in busy:
                    continue
                if request_data.get("not_before", 0) > now:
                    busy.add(user_id)
                    continue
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

    async def add_to_queue(self, func: Callable, user_id: int, *args, reserved: bool = False, **kwargs):
        """Queue a request; `reserved` means reserve_place() already counted it."""
        if self.is_shutdown:
            raise RuntimeError("rate limiter is shut down")
        if not self.enabled:
            await func(*args, **kwargs)
            return

        request_data = {'func': func, 'user_id': user_id, 'args': args, 'kwargs': kwargs}
        is_priority = await self.get_user_priority(user_id) == 'authorized'

        async with self.request_lock:
            if self.is_shutdown:
                raise RuntimeError("rate limiter is shut down")
            if not reserved and not self.reserve_place(user_id):
                raise UserQueueFullError("User queue limit reached")
            total_queued = len(self.request_queue) + len(self.priority_queue)
            if total_queued >= self.max_queue_size:
                self._release_place(user_id)
                raise QueueFullError("Queue is full")

            if is_priority:
                self.priority_queue.append(request_data)
                queue_name = "priority"
            else:
                self.request_queue.append(request_data)
                queue_name = "regular"

            logger.debug(f"Added request for user {user_id} to {queue_name} queue. Total queued: {total_queued + 1}")
            self.request_event.set()

    async def request_executor(self):
        """Run queued requests a few at a time, each user's one by one and in order."""
        logger.debug("Request executor started.")
        jobs: set[asyncio.Task[None]] = set()

        def finished(job: asyncio.Task[None]) -> None:
            # Wake the executor only once the slot is really free.
            jobs.discard(job)
            self.request_event.set()

        while not self._shutdown:
            try:
                await self.request_event.wait()

                async with self.request_lock:
                    queued = bool(self.priority_queue or self.request_queue)
                    picked = self._pop_next_eligible() if len(jobs) < MAX_CONCURRENT_REQUESTS else None
                    if picked is None:
                        self.request_event.clear()
                if picked is None:
                    if queued:
                        # A new or finished request wakes this; a freed rate-limit slot does not.
                        with contextlib.suppress(TimeoutError):
                            await asyncio.wait_for(self.request_event.wait(), QUEUE_RECHECK_SECONDS)
                        self.request_event.set()
                    continue
                request_data, queue_type = picked

                user_id = request_data['user_id']
                if not self.is_owner(user_id) and not await self.check_limits(user_id, record=True):
                    if not self._shutdown:
                        await self._requeue_request(request_data, queue_type)
                        await asyncio.sleep(0.5)
                    continue

                if self._shutdown:
                    continue
                self._running_users.add(user_id)
                job = asyncio.create_task(self._run_request(request_data, queue_type))
                jobs.add(job)
                job.add_done_callback(finished)
            except asyncio.CancelledError:
                logger.debug("Request executor cancelled, shutting down.")
                for job in jobs:
                    job.cancel()
                break
            except Exception as e:
                logger.critical(f"Critical error in request executor: {e}", exc_info=True)
                if self.is_shutdown:
                    break
                await asyncio.sleep(5)

        # Work in progress may finish after a shutdown, unless the executor is cancelled.
        while jobs:
            try:
                await asyncio.wait(tuple(jobs))
            except asyncio.CancelledError:
                for job in jobs:
                    job.cancel()

    async def _run_request(self, request_data: dict, queue_type: str) -> None:
        user_id = request_data['user_id']
        logger.debug(f"Processing request for user {user_id} from {queue_type} queue.")
        requeued = False
        start_time = time.monotonic()
        try:
            await request_data['func'](*request_data['args'], **request_data['kwargs'])
            self.processing_times.append(time.monotonic() - start_time)
        except FLOOD_WAIT_ERRORS as e:
            requeued = await self._retry_after_flood(e, request_data, queue_type)
        except Exception as e:
            logger.error(f"Error processing queued request for user {user_id}: {e}", exc_info=True)
        finally:
            self._running_users.discard(user_id)
            if not requeued:
                self._release_place(user_id)

    async def _retry_after_flood(
        self, e: FloodWait | FloodPremiumWait, request_data: dict, queue_type: str
    ) -> bool:
        """Queue the request again for after the wait; False when it is dropped."""
        user_id = request_data['user_id']
        wait = flood_wait_seconds(e)
        retries = request_data.get('_flood_retries', 0)
        if retries >= 3 or wait > DEFAULT_MAX_FLOOD_WAIT_SECONDS:
            logger.warning(
                f"{type(e).__name__} for user {user_id}: dropping the queued request after "
                f"{retries} retries and a {wait}s wait.")
            await self._notify_dropped_request(request_data, user_id)
            return False
        request_data['_flood_retries'] = retries + 1
        logger.warning(f"{type(e).__name__} for user {user_id}, retrying in {wait}s.")
        # Waiting in the queue leaves the slot to other users.
        request_data['not_before'] = time.time() + wait
        return await self._requeue_request(request_data, queue_type)

    async def _notify_dropped_request(self, request_data: dict, user_id: int) -> None:
        notification_msg = request_data.get("kwargs", {}).get("notification_msg")
        if notification_msg is None:
            return
        try:
            await with_flood_retry(
                lambda: notification_msg.edit_text(
                    "Request could not be processed due to Telegram rate limits. Please try again later."
                ),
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

    async def _requests_ahead(self, user_id: int) -> int:
        ahead = len(self.priority_queue)
        if not await self.is_authorized_user(user_id):
            ahead += len(self.request_queue)
        return ahead

    @staticmethod
    def _slot_wait(timestamps: deque[float] | None, limit: int, window: float, ahead: int, now: float) -> float:
        """Seconds until a window has room, once `ahead` earlier requests took their slots."""
        recent = deque(timestamps or (), maxlen=limit)
        for _ in range(ahead + 1):
            recent.append(max(now, recent[0] + window) if len(recent) == limit else now)
        return recent[-1] - now

    async def estimate_wait_time(self, user_id: int) -> float:
        """Seconds until a request sent now is likely to run."""
        if self.is_owner(user_id):
            return 0.0
        now = time.time()
        ahead = await self._requests_ahead(user_id)
        own = sum(request['user_id'] == user_id for queue in (self.priority_queue, self.request_queue)
                  for request in queue)
        average = sum(self.processing_times) / len(self.processing_times) if self.processing_times else 1.0
        waits = [
            # Other users' requests delay this one only by their running time, not by their rate limits.
            ahead * average / MAX_CONCURRENT_REQUESTS,
            self._slot_wait(
                self.user_requests.get(user_id), self.max_requests_per_period,
                self.rate_limit_period_seconds, own, now),
        ]
        if self.global_rate_limit_enabled:
            waits.append(self._slot_wait(
                self.global_requests, self.max_global_requests_per_minute, 60, ahead, now))
        return max(waits)


rate_limiter = RateLimiter()
_direct_slots = asyncio.Semaphore(MAX_CONCURRENT_DIRECT_REQUESTS)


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

    if await rate_limiter.check_limits(user_id, record=True):
        async with _direct_slots:
            if not rate_limiter.is_shutdown:
                await handler(bot, message, *args, **kwargs)
        return

    if not rate_limiter.reserve_place(user_id):
        await send_user_queue_full_message(bot, message)
        return

    is_channel = rl_user_id is not None and rl_user_id < 0

    if not is_channel:
        try:
            user_priority = await rate_limiter.get_user_priority(user_id)
            if rate_limiter.is_shutdown:
                return
            notification_msg = await send_queue_notification(
                bot, message, is_priority=(user_priority == 'authorized')
            )
            kwargs['notification_msg'] = notification_msg
        except Exception as e:
            logger.error(f"Error sending queue notification for user {user_id}: {e}", exc_info=True)

    try:
        await rate_limiter.add_to_queue(handler, user_id, bot, message, *args, reserved=True, **kwargs)
        logger.debug(f"Request for user {user_id} queued.")
    except QueueFullError:
        logger.warning(f"Queue full, request for user {user_id} rejected.")
        if not is_channel:
            await send_queue_full_message(bot, message, kwargs.get('notification_msg'))
    except RuntimeError:
        if rate_limiter.is_shutdown:
            logger.debug("Ignoring request queued during rate limiter shutdown.")
            return
        raise
    except Exception as e:
        logger.error(f"Error adding request to queue for user {user_id}: {e}", exc_info=True)
        if not is_channel:
            await send_queue_full_message(bot, message, kwargs.get('notification_msg'))


async def _notice_text(user_id: int, template: str, **format_kwargs) -> str:
    if "{wait_estimate}" in template:
        minutes = max(1, math.ceil(await rate_limiter.estimate_wait_time(user_id) / 60))
        format_kwargs |= {"wait_estimate": minutes, "s": "s" if minutes > 1 else ""}
    return template.format(**format_kwargs)


async def _send_notification(bot: Client, message: Message, template: str, **format_kwargs):
    try:
        if message.from_user:
            user_id = message.from_user.id
            chat = message.chat
            if chat is None or chat.id is None:
                logger.error(f"Cannot notify user {user_id} for message {message.id}: no chat ID.")
                return None
            chat_id = chat.id
            text = await _notice_text(user_id, template, **format_kwargs)

            return await with_flood_retry(
                lambda: bot.send_message(
                    chat_id=chat_id,
                    text=text,
                    reply_to_message_id=message.id
                ),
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


async def send_queue_notification(bot: Client, message: Message, is_priority: bool):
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
    return await _send_notification(bot, message, template, **params)


async def send_queue_full_message(bot: Client, message: Message, notification_msg: Message | None = None):
    """Replace the "In Queue" notice, or send a new message if there is none to edit."""
    if notification_msg and message.from_user and await safe_edit_message(
            notification_msg, await _notice_text(message.from_user.id, MSG_RATE_LIMIT_QUEUE_FULL)):
        return
    await _send_notification(bot, message, MSG_RATE_LIMIT_QUEUE_FULL)


async def send_user_queue_full_message(bot: Client, message: Message):
    user_id = message.from_user.id if message.from_user else "channel"
    logger.warning(f"Queue limit reached, request for user {user_id} rejected.")
    limit = rate_limiter.user_queue_limit
    await _send_notification(
        bot, message, MSG_RATE_LIMIT_USER_QUEUE_FULL, limit=limit, s1="s" if limit > 1 else "")

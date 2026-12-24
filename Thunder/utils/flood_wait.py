"""Telegram FloodWait sleep and retry helpers."""
import asyncio
import math
from collections.abc import Awaitable, Callable

from pyrogram.errors import Flood, FloodPremiumWait, FloodWait

from Thunder.utils.logger import logger

# Rate-limit wait errors that carry a retry delay (unlike 2FA/takeout/slowmode Flood errors).
FLOOD_WAIT_ERRORS = (FloodWait, FloodPremiumWait)
UNKNOWN_WAIT = 60
MAX_FLOOD_WAIT_SECONDS = 86_400 * 365
# Longest wait with_flood_retry sleeps out by default. SLEEP_THRESHOLD must stay below it:
# wzgram sleeps out shorter waits itself, before this limit is checked.
DEFAULT_MAX_FLOOD_WAIT_SECONDS = 300.0


def flood_wait_seconds(e: Flood) -> int | float:
    """Seconds Telegram asked for, clamped to [0, MAX_FLOOD_WAIT_SECONDS]; UNKNOWN_WAIT if invalid."""
    raw_value = getattr(e, "value", None)
    value = raw_value
    if isinstance(value, str):
        try:
            value = int(value)
        except (ValueError, OverflowError):
            try:
                value = float(value)
            except (ValueError, OverflowError):
                value = None
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or (isinstance(value, float) and not math.isfinite(value))):
        preview = repr(raw_value)
        if len(preview) > 80:
            preview = f"{preview[:77]}..."
        logger.warning(f"{type(e).__name__}.value is not a duration ({preview}); waiting {UNKNOWN_WAIT}s")
        return UNKNOWN_WAIT
    if value < 0:
        return 0
    return min(value, MAX_FLOOD_WAIT_SECONDS)


async def sleep_flood_wait(
    e: FloodWait | FloodPremiumWait,
    *,
    seconds: int | float | None = None,
) -> None:
    """Sleep out a flood error without retrying."""
    await asyncio.sleep(flood_wait_seconds(e) if seconds is None else seconds)


class FloodBudget:
    """Caps one operation's flood retries and total sleep until it makes progress."""

    __slots__ = ("max_retries", "max_seconds", "retries", "total_wait")

    def __init__(self, *, max_retries: int = 3, max_seconds: float = 300) -> None:
        self.max_retries = max_retries
        self.max_seconds = max_seconds
        self.retries = 0
        self.total_wait = 0.0

    def reset(self) -> None:
        self.retries = 0
        self.total_wait = 0.0

    def claim(self, wait: float) -> bool:
        """Take one retry for `wait` seconds; False when either cap would be exceeded."""
        try:
            finite = math.isfinite(wait)
        except OverflowError:
            return False
        if not finite:
            return False
        clamped = max(0.0, float(wait))
        if self.retries >= self.max_retries or self.total_wait + clamped > self.max_seconds:
            return False
        self.retries += 1
        self.total_wait += clamped
        return True


class Deadline:
    """One absolute budget (monotonic clock) shared by the phases of an operation."""

    __slots__ = ("_expires_at",)

    def __init__(self, seconds: float) -> None:
        self._expires_at = asyncio.get_running_loop().time() + seconds

    def remaining(self) -> float:
        return self._expires_at - asyncio.get_running_loop().time()

    def capped(self, max_wait: float | None) -> float:
        """The smaller of an independent cap and the time left on this deadline."""
        remaining = self.remaining()
        return remaining if max_wait is None else min(max_wait, remaining)


async def with_flood_retry[T](
    call: Callable[[], Awaitable[T]],
    *,
    attempts: int = 2,
    max_wait: float | None = DEFAULT_MAX_FLOOD_WAIT_SECONDS,
    deadline: Deadline | None = None,
) -> T:
    """Run `call`, sleeping out a FloodWait before retrying.

    `attempts` counts total tries. A wait longer than `max_wait` or than the
    time left on `deadline` is re-raised unchanged so the caller keeps the wait
    value for Retry-After. `max_wait=None` removes the first limit.
    """
    if attempts < 1:
        raise ValueError("attempts must be at least 1")
    for attempt in range(1, attempts):
        try:
            return await call()
        except FLOOD_WAIT_ERRORS as e:
            wait = flood_wait_seconds(e)
            budget = max_wait if deadline is None else deadline.capped(max_wait)
            if budget is not None and wait > budget:
                logger.debug(
                    f"{type(e).__name__}: {wait}s exceeds the {budget:.0f}s budget; giving up")
                raise
            logger.debug(f"{type(e).__name__}: sleeping {wait}s before try {attempt + 1} of {attempts}")
            await asyncio.sleep(wait)
            if deadline is not None and deadline.remaining() <= 0:
                # The wait consumed the budget; retrying would only time out
                # and lose Telegram's wait value. Re-raise the FloodWait.
                raise
    return await call()

"""Telegram FloodWait sleep and retry helpers."""
import asyncio
import math
from collections.abc import Awaitable, Callable

from pyrogram.errors import Flood, FloodPremiumWait, FloodWait

from Thunder.utils.logger import logger

# Rate-limit wait errors that carry a retry delay (unlike 2FA/takeout/slowmode Flood errors).
FLOOD_WAIT_ERRORS = (FloodWait, FloodPremiumWait)
UNKNOWN_WAIT = 60
# One retry never sleeps longer than this unless a caller passes another budget.
DEFAULT_MAX_FLOOD_WAIT_SECONDS = 300.0


def flood_wait_seconds(e: Flood) -> int | float:
    """Seconds Telegram asked for, clamped at 0; UNKNOWN_WAIT when .value is not a duration."""
    value = e.value
    if isinstance(value, str):
        try:
            value = int(value)
        except ValueError:
            try:
                value = float(value)
            except ValueError:
                value = None
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or (isinstance(value, float) and not math.isfinite(value))):
        logger.warning(f"{type(e).__name__}.value is not a duration ({e.value!r}); waiting {UNKNOWN_WAIT}s")
        return UNKNOWN_WAIT
    return value if value >= 0 else 0


async def sleep_flood_wait(
    e: FloodWait | FloodPremiumWait,
    *,
    seconds: int | float | None = None,
) -> None:
    """Sleep out a flood error without retrying."""
    await asyncio.sleep(flood_wait_seconds(e) if seconds is None else seconds)


class FloodBudget:
    """Caps one operation's flood retries and total sleep, however many calls it spans."""

    __slots__ = ("max_retries", "max_seconds", "retries", "total_wait")

    def __init__(self, *, max_retries: int = 3, max_seconds: float = 300) -> None:
        self.max_retries = max_retries
        self.max_seconds = max_seconds
        self.retries = 0
        self.total_wait = 0.0

    def claim(self, wait: float) -> bool:
        """Take one retry for `wait` seconds; False when either cap would be exceeded."""
        if self.retries >= self.max_retries or self.total_wait + wait > self.max_seconds:
            return False
        self.retries += 1
        self.total_wait += wait
        return True


class Deadline:
    """One absolute budget (monotonic clock) shared by the phases of an operation."""

    __slots__ = ("_expires_at",)

    def __init__(self, seconds: float) -> None:
        self._expires_at = asyncio.get_running_loop().time() + seconds

    def remaining(self) -> float:
        return self._expires_at - asyncio.get_running_loop().time()


async def with_flood_retry[T](
    call: Callable[[], Awaitable[T]],
    *,
    attempts: int = 2,
    max_wait: float | None = None,
) -> T:
    """Run `call`, sleeping out a FloodWait before retrying.

    `attempts` counts total tries. A wait longer than `max_wait` is re-raised
    unchanged so the caller keeps the wait value for Retry-After.
    """
    if attempts < 1:
        raise ValueError("attempts must be at least 1")
    for attempt in range(1, attempts):
        try:
            return await call()
        except FLOOD_WAIT_ERRORS as e:
            wait = flood_wait_seconds(e)
            if max_wait is not None and wait > max_wait:
                logger.debug(
                    f"{type(e).__name__}: {wait}s exceeds the {max_wait}s budget; giving up")
                raise
            logger.debug(f"{type(e).__name__}: sleeping {wait}s before try {attempt + 1} of {attempts}")
            await asyncio.sleep(wait)
    return await call()

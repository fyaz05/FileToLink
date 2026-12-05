"""Telegram FloodWait sleep and retry helpers."""
import asyncio
import math
from collections.abc import Awaitable, Callable

from pyrogram.errors import FloodPremiumWait, FloodWait

from Thunder.utils.logger import logger

FLOOD_WAIT_ERRORS = (FloodWait, FloodPremiumWait)


def flood_wait_seconds(e: FloodWait | FloodPremiumWait) -> int | float:
    """wzgram types Flood.value as int | str | None; Telegram sends non-negative seconds."""
    value = e.value
    num: int | float | None = None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        num = value
    elif isinstance(value, str):
        try:
            num = int(value)
        except ValueError:
            pass
    if num is None:
        raise TypeError(f"{type(e).__name__}.value is not a number: {value!r}")
    if not math.isfinite(num) or num < 0:
        raise ValueError(f"{type(e).__name__}.value must be finite and non-negative: {value!r}")
    return num


async def sleep_flood_wait(e: FloodWait | FloodPremiumWait) -> None:
    """Sleep out a FloodWait or FloodPremiumWait without retrying."""
    await asyncio.sleep(flood_wait_seconds(e))


async def with_flood_retry[T](call: Callable[[], Awaitable[T]], *, attempts: int = 2) -> T:
    """Run `call`, sleeping out a FloodWait before retrying. `attempts` counts total tries."""
    if attempts < 1:
        raise ValueError("attempts must be at least 1")
    for attempt in range(1, attempts):
        try:
            return await call()
        except FloodWait as e:
            wait = flood_wait_seconds(e)
            logger.debug(f"FloodWait: sleeping {wait}s before try {attempt + 1} of {attempts}")
            await asyncio.sleep(wait)
    return await call()

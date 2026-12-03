"""Telegram FloodWait sleep and retry helpers."""
import asyncio
from typing import Awaitable, Callable, TypeVar

from pyrogram.errors import FloodWait

from Thunder.utils.logger import logger

T = TypeVar("T")


def flood_wait_seconds(e: FloodWait) -> int | float:
    """wzgram types FloodWait.value as int | str | None; Telegram sends seconds."""
    value = e.value
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            pass
    raise TypeError(f"FloodWait.value is not a number: {value!r}")


async def sleep_flood_wait(e: FloodWait) -> None:
    """Sleep out a FloodWait without retrying."""
    await asyncio.sleep(flood_wait_seconds(e))


async def with_flood_retry(call: Callable[[], Awaitable[T]], *, attempts: int = 2) -> T:
    """Run `call`, sleeping out a FloodWait before retrying. `attempts` counts total tries."""
    for attempt in range(1, attempts):
        try:
            return await call()
        except FloodWait as e:
            wait = flood_wait_seconds(e)
            logger.debug(f"FloodWait: sleeping {wait}s before try {attempt + 1} of {attempts}")
            await asyncio.sleep(wait)
    return await call()

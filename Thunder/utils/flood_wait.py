"""One place for the Telegram FloodWait policy: how long to sleep, how often to retry."""
import asyncio
from typing import Awaitable, Callable, TypeVar

from pyrogram.errors import FloodWait

from Thunder.utils.logger import logger

T = TypeVar("T")


def flood_wait_seconds(e: FloodWait) -> int:
    """wzgram types FloodWait.value as int | str | None; Telegram always sends an int."""
    value = e.value
    if not isinstance(value, int):
        raise TypeError(f"FloodWait.value is not an int: {value!r}")
    return value


async def sleep_flood_wait(e: FloodWait) -> None:
    """Sleep out a FloodWait without retrying the call that raised it."""
    await asyncio.sleep(flood_wait_seconds(e))


async def with_flood_retry(call: Callable[[], Awaitable[T]], *, attempts: int = 2) -> T:
    """Run `call`, sleeping out a FloodWait before retrying. `attempts` counts total tries."""
    for attempt in range(1, attempts):
        try:
            return await call()
        except FloodWait as e:
            logger.debug(f"FloodWait: sleeping {flood_wait_seconds(e)}s before try {attempt + 1} of {attempts}")
            await sleep_flood_wait(e)
    return await call()

"""Stream Telegram file ranges without buffering whole files.

The retry loop is manual rather than with_flood_retry() because a retry resumes at a chunk
offset and every attempt shares one FloodBudget across the fetches it triggers.
"""

from collections.abc import AsyncGenerator
from contextlib import aclosing
from typing import Any

from pyrogram import Client
from pyrogram.errors import FileReferenceExpired, FloodPremiumWait, FloodWait
from pyrogram.types import Message

from Thunder.server.exceptions import FileNotFound, StreamRetryable, StreamThrottled
from Thunder.utils.file_properties import (
    extension_from_media_name,
    first_message,
    get_media,
    optional_mime_from_media,
)
from Thunder.utils.flood_wait import (
    FLOOD_WAIT_ERRORS,
    FloodBudget,
    flood_wait_seconds,
    sleep_flood_wait,
)
from Thunder.utils.logger import logger
from Thunder.vars import Var

# Must match the 1 MiB chunk stream_media() reads; stream_routes slices with it.
CHUNK_SIZE = 1024 * 1024
MAX_FILE_REF_RETRIES = 2


def _advance_window(chunk_offset: int, chunk_limit: int, yielded_chunks: int) -> tuple[int, int, bool]:
    """Advance chunk cursor; returns (offset, limit, done) when a bounded range finishes."""
    done = False
    if yielded_chunks:
        chunk_offset += yielded_chunks
        if chunk_limit > 0:
            chunk_limit = max(chunk_limit - yielded_chunks, 0)
            done = chunk_limit == 0
    return chunk_offset, chunk_limit, done


async def _wait_for_flood(e: FloodWait | FloodPremiumWait, budget: FloodBudget, context: str) -> None:
    """Sleep out `e` after charging it to `budget`; raise StreamThrottled when the budget is spent."""
    wait = flood_wait_seconds(e)
    if not budget.claim(wait):
        raise StreamThrottled(wait) from e
    logger.debug(f"{type(e).__name__}: {context}, sleep {wait}s")
    await sleep_flood_wait(e)


class ByteStreamer:
    __slots__ = ('chat_id', 'client')

    def __init__(self, client: Client) -> None:
        self.client = client
        self.chat_id = int(Var.BIN_CHANNEL)

    async def get_message(self, message_id: int, budget: FloodBudget | None = None) -> Message:
        # A caller that spans several fetches passes one budget so the caps stay per-operation.
        budget = budget or FloodBudget()
        while True:
            try:
                message = first_message(await self.client.get_messages(self.chat_id, message_id))
                break
            except FLOOD_WAIT_ERRORS as e:
                await _wait_for_flood(e, budget, "get_message")
            except Exception as e:
                logger.debug(f"Error fetching message {message_id}: {e}", exc_info=True)
                raise FileNotFound(f"Message {message_id} not found") from e

        if not message or not message.media:
            raise FileNotFound(f"Message {message_id} not found")
        return message

    async def stream_file(
        self,
        media_ref: int | Message,
        offset: int = 0,
        limit: int = 0,
        budget: FloodBudget | None = None,
    ) -> AsyncGenerator[bytes]:
        chunk_offset = offset // CHUNK_SIZE
        chunk_limit = 0
        if limit > 0:
            chunk_limit = ((offset % CHUNK_SIZE) + limit + CHUNK_SIZE - 1) // CHUNK_SIZE

        # One budget for the whole operation, initial fetch included; a caller
        # that resolved the target itself passes the budget it already spent from.
        budget = budget or FloodBudget()
        target = await self.get_message(media_ref, budget) if isinstance(media_ref, int) else media_ref
        refresh_id = media_ref if isinstance(media_ref, int) else getattr(target, "id", None)

        last_error: Exception | None = None
        started_stream = False
        file_ref_retries = 0

        while True:
            yielded_chunks = 0
            try:
                async with aclosing(
                    self.client.stream_media(target, offset=chunk_offset, limit=chunk_limit)
                ) as stream:
                    async for chunk in stream:
                        started_stream = True
                        yielded_chunks += 1
                        yield chunk
                return
            except FLOOD_WAIT_ERRORS as e:
                chunk_offset, chunk_limit, done = _advance_window(
                    chunk_offset, chunk_limit, yielded_chunks
                )
                if done:
                    return
                await _wait_for_flood(e, budget, "stream_file")
            except Exception as e:
                if isinstance(e, FileReferenceExpired):
                    chunk_offset, chunk_limit, done = _advance_window(
                        chunk_offset, chunk_limit, yielded_chunks
                    )
                    if done:
                        return
                    if isinstance(refresh_id, int) and file_ref_retries < MAX_FILE_REF_RETRIES:
                        file_ref_retries += 1
                        logger.debug(f"FileReferenceExpired: refreshing message {refresh_id}")
                        target = await self.get_message(refresh_id, budget)
                        continue
                    # Still expired after fresh references: the file exists, so
                    # a 404 would be a lie; ask the caller to retry instead.
                    raise StreamRetryable(2, "Telegram file reference kept expiring") from e
                last_error = e
                logger.debug(f"Error streaming media: {e}", exc_info=True)
                if started_stream:
                    raise
                break

        raise FileNotFound(f"Unable to stream file: {last_error}") from last_error

    def get_file_info_sync(self, message: Message) -> dict[str, Any]:
        media = get_media(message)
        if not media:
            return {"message_id": message.id, "error": "No media"}

        media_type = type(media).__name__.lower()
        file_name = getattr(media, 'file_name', None) or f"Thunder_{message.id}.{extension_from_media_name(media_type)}"
        mime_type = optional_mime_from_media(media)

        return {
            "message_id": message.id,
            "file_size": getattr(media, 'file_size', 0) or 0,
            "file_name": file_name,
            "mime_type": mime_type,
            "unique_id": getattr(media, 'file_unique_id', None),
            "media_type": media_type
        }

    async def get_file_info(self, message_id: int) -> dict[str, Any]:
        try:
            message = await self.get_message(message_id)
            return self.get_file_info_sync(message)
        except StreamRetryable:
            raise  # an error dict here would be read downstream as a missing file
        except Exception as e:
            logger.debug(f"Error getting file info for {message_id}: {e}", exc_info=True)
            return {"message_id": message_id, "error": str(e)}

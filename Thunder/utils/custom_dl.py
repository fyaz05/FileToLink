"""Stream Telegram file ranges without buffering whole files.

The retry loop is manual rather than with_flood_retry() because a retry resumes at a chunk
offset and every attempt shares one FloodBudget across the fetches it triggers.
"""

import asyncio
import logging
import math
import re
import time
from collections import OrderedDict
from collections.abc import AsyncGenerator
from contextlib import aclosing
from contextvars import ContextVar
from typing import Any

from pyrogram import Client
from pyrogram.errors import (
    ChannelInvalid,
    FileReferenceEmpty,
    FileReferenceExpired,
    FileReferenceInvalid,
    FloodPremiumWait,
    FloodWait,
    MessageIdInvalid,
    RPCError,
)
from pyrogram.types import Message

from Thunder.server.exceptions import FileNotFound, StreamRetryable, StreamThrottled
from Thunder.utils.file_properties import (
    default_media_name,
    extension_from_media_name,
    fetch_message,
    get_media,
    get_uniqid,
    optional_mime_from_media,
)
from Thunder.utils.flood_wait import (
    FLOOD_WAIT_ERRORS,
    UNKNOWN_WAIT,
    Deadline,
    FloodBudget,
    flood_wait_seconds,
    sleep_flood_wait,
)
from Thunder.utils.logger import logger
from Thunder.vars import Var

# Must match the 1 MiB chunk stream_media() reads; stream_routes slices with it.
CHUNK_SIZE = 1024 * 1024
MAX_FILE_REF_RETRIES = 2
FILE_REFERENCE_ERRORS = (FileReferenceExpired, FileReferenceEmpty, FileReferenceInvalid)
# Failures of the connection or the bot (lost channel access, revoked token), not proof that
# the file is missing; only MessageIdInvalid is.
RETRYABLE_STREAM_ERRORS = (OSError, RPCError)
# Bounds edited-message staleness and per-client memory.
MESSAGE_CACHE_TTL_SECONDS = 60
MESSAGE_CACHE_MAX_ITEMS = 128
_MESSAGE_CACHE_INVALID_ERRORS = (MessageIdInvalid, ChannelInvalid)
_GET_FILE_LOGGERS = frozenset({Client.get_file.__module__, "pyrogram.session.session"})
_WZGRAM_WAIT_PATTERN = re.compile(
    r"waiting for\s+([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s+seconds?\b",
    re.IGNORECASE,
)


class _StreamFloodPolicy:
    """Shared cap for surfaced waits and WZGram waits logged before its internal sleep."""

    __slots__ = ("budget", "max_wait", "deadline", "started_stream")

    def __init__(self, budget: FloodBudget, max_wait: float | None, deadline: Deadline | None):
        self.budget = budget
        self.max_wait = max_wait
        self.deadline = deadline
        self.started_stream = False

    def cap(self) -> float | None:
        if self.deadline is None or self.started_stream:
            return self.max_wait
        return self.deadline.capped(self.max_wait)

    def charge_internal_wait(self, wait: float) -> None:
        cap = self.cap()
        if cap is not None and wait > cap:
            raise StreamThrottled(wait)
        # wzgram's parallel workers each report the same short wait and retry it themselves, so
        # reports are not retries. Once streaming, the caller's idle timeout bounds a lack of progress.
        if not self.started_stream and not self.budget.claim(wait, retry=False):
            raise StreamThrottled(wait)


_active_stream_flood_policy: ContextVar[_StreamFloodPolicy | None] = ContextVar(
    "active_stream_flood_policy", default=None
)


def _charge_wzgram_internal_flood_wait(record: logging.LogRecord) -> bool:
    """Charge WZGram's pre-sleep GetFile warning to the current stream's budget."""
    if record.name not in _GET_FILE_LOGGERS:
        return True
    policy = _active_stream_flood_policy.get()
    if policy is None:
        return True
    try:
        message = record.getMessage()
    except (IndexError, KeyError, TypeError, ValueError):
        message = str(record.msg)
    lowered_message = message.lower()
    if "upload.getfile" not in lowered_message or "wait" not in lowered_message:
        return True
    match = _WZGRAM_WAIT_PATTERN.search(message)
    try:
        wait = float(match.group(1)) if match else float(UNKNOWN_WAIT)
    except (ValueError, OverflowError):
        wait = float(UNKNOWN_WAIT)
    if not math.isfinite(wait):
        wait = float(UNKNOWN_WAIT)
    policy.charge_internal_wait(max(wait, 0.0))
    return True


# WZGram 3.x catches short upload.GetFile FloodWaits in both Client.get_file
# and Session._invoke and logs before sleeping. Worker tasks inherit this
# ContextVar, so the shared budget stops the dependency before that sleep.
for _logger_name in _GET_FILE_LOGGERS:
    logging.getLogger(_logger_name).addFilter(_charge_wzgram_internal_flood_wait)


def _advance_window(chunk_offset: int, chunk_limit: int, yielded_chunks: int) -> tuple[int, int, bool]:
    """Advance chunk cursor; returns (offset, limit, done) when a bounded range finishes."""
    done = False
    if yielded_chunks:
        chunk_offset += yielded_chunks
        if chunk_limit > 0:
            chunk_limit = max(chunk_limit - yielded_chunks, 0)
            done = chunk_limit == 0
    return chunk_offset, chunk_limit, done


async def _wait_for_flood(
    e: FloodWait | FloodPremiumWait,
    budget: FloodBudget,
    context: str,
    max_wait: float | None = None,
) -> None:
    """Sleep out `e` after charging it to `budget`; raise StreamThrottled when either cap is spent."""
    wait = flood_wait_seconds(e)
    if max_wait is not None and wait > max_wait:
        # Keep the wait value: the route turns it into Retry-After.
        raise StreamThrottled(wait) from e
    if not budget.claim(wait):
        raise StreamThrottled(wait) from e
    logger.debug(f"{type(e).__name__}: {context}, sleep {wait}s")
    await sleep_flood_wait(e, seconds=wait)


class ByteStreamer:
    __slots__ = (
        'chat_id',
        'client',
        '_message_cache',
        '_cache_generations',
        '_eviction_seq',
        '_evicted_floor',
        '_active_fetches',
        '_inflight_messages',
    )

    def __init__(self, client: Client) -> None:
        self.client = client
        self.chat_id = int(Var.BIN_CHANNEL)
        self._message_cache: OrderedDict[int, tuple[float, Message]] = OrderedDict()
        self._cache_generations: OrderedDict[int, int] = OrderedDict()
        self._eviction_seq = 0
        self._evicted_floor = 0
        self._active_fetches: dict[int, int] = {}
        self._inflight_messages: dict[int, asyncio.Task[Message]] = {}

    def _message_generation(self, message_id: int) -> int:
        return self._cache_generations.get(message_id, self._evicted_floor)

    def _cached_message(self, message_id: int) -> Message | None:
        cached = self._message_cache.get(message_id)
        if cached is None:
            return None
        expires_at, message = cached
        if time.monotonic() >= expires_at:
            self._message_cache.pop(message_id, None)
            return None
        self._message_cache.move_to_end(message_id)
        return message

    def _remember_message(self, message_id: int, message: Message) -> None:
        self._message_cache[message_id] = (time.monotonic() + MESSAGE_CACHE_TTL_SECONDS, message)
        self._message_cache.move_to_end(message_id)
        while len(self._message_cache) > MESSAGE_CACHE_MAX_ITEMS:
            self._message_cache.popitem(last=False)

    def _evict_message(self, message_id: int | None) -> None:
        if message_id is None:
            return
        had_cache = self._message_cache.pop(message_id, None) is not None
        had_inflight = self._inflight_messages.pop(message_id, None) is not None
        if had_cache or had_inflight or message_id in self._active_fetches:
            self._eviction_seq += 1
            self._cache_generations[message_id] = self._eviction_seq
            self._cache_generations.move_to_end(message_id)
            max_generations = max(1, MESSAGE_CACHE_MAX_ITEMS * 4)
            while len(self._cache_generations) > max_generations:
                _, evicted_seq = self._cache_generations.popitem(last=False)
                if evicted_seq > self._evicted_floor:
                    self._evicted_floor = evicted_seq

    async def _fetch_message_uncached(
        self,
        message_id: int,
        budget: FloodBudget,
        *,
        max_flood_wait: float | None = None,
        deadline: Deadline | None = None,
    ) -> Message:
        self._active_fetches[message_id] = self._active_fetches.get(message_id, 0) + 1
        generation = self._message_generation(message_id)
        try:
            while True:
                try:
                    message = await fetch_message(
                        self.client, self.chat_id, message_id, deadline=deadline)
                    break
                except FLOOD_WAIT_ERRORS as e:
                    # Recompute at flood time: the fetch may have consumed most of
                    # the deadline since this call started.
                    cap = max_flood_wait if deadline is None else deadline.capped(max_flood_wait)
                    await _wait_for_flood(e, budget, "get_message", cap)
                    if deadline is not None and deadline.remaining() <= 0:
                        # The sleep consumed the budget; preserve the flood value
                        # for the route's 503 Retry-After response.
                        raise StreamThrottled(flood_wait_seconds(e)) from e
                except Exception as e:
                    if isinstance(e, _MESSAGE_CACHE_INVALID_ERRORS):
                        self._evict_message(message_id)
                    if isinstance(e, RETRYABLE_STREAM_ERRORS) and not isinstance(e, MessageIdInvalid):
                        raise StreamRetryable(2, f"Telegram did not answer ({type(e).__name__})") from e
                    logger.debug(f"Error fetching message {message_id}: {e}", exc_info=True)
                    raise FileNotFound(f"Message {message_id} not found") from e

            if not message or not message.media:
                self._evict_message(message_id)
                raise FileNotFound(f"Message {message_id} not found")
            if generation == self._message_generation(message_id):
                self._remember_message(message_id, message)
            return message
        finally:
            remaining = self._active_fetches.get(message_id, 1) - 1
            if remaining <= 0:
                self._active_fetches.pop(message_id, None)
            else:
                self._active_fetches[message_id] = remaining

    async def get_message(
        self,
        message_id: int,
        budget: FloodBudget | None = None,
        *,
        max_flood_wait: float | None = None,
        deadline: Deadline | None = None,
    ) -> Message:
        cached = self._cached_message(message_id)
        if cached is not None:
            return cached
        active_budget = budget or FloodBudget()
        if budget is not None or max_flood_wait is not None or deadline is not None:
            return await self._fetch_message_uncached(
                message_id, active_budget, max_flood_wait=max_flood_wait, deadline=deadline
            )
        task = self._inflight_messages.get(message_id)
        if task is None or task.done():
            task = asyncio.create_task(
                self._fetch_message_uncached(message_id, active_budget),
                name=f"fetch_message_{message_id}",
            )
            self._inflight_messages[message_id] = task

            def _cleanup(done: asyncio.Task[Message]) -> None:
                if self._inflight_messages.get(message_id) is done:
                    self._inflight_messages.pop(message_id, None)
                if not done.cancelled():
                    done.exception()

            task.add_done_callback(_cleanup)
        return await asyncio.shield(task)

    async def stream_file(
        self,
        media_ref: int | Message,
        offset: int = 0,
        limit: int = 0,
        budget: FloodBudget | None = None,
        max_flood_wait: float | None = None,
        deadline: Deadline | None = None,
        expected_unique_id: str | None = None,
    ) -> AsyncGenerator[bytes]:
        """Yield chunks; `expected_unique_id` rejects a message whose media is another file."""
        # One budget for the whole operation, initial fetch included; a caller
        # that resolved the target itself passes the budget it already spent from.
        budget = budget or FloodBudget()
        policy = _StreamFloodPolicy(budget, max_flood_wait, deadline)
        stream = self._stream_file_with_policy(
            media_ref, offset, limit, budget, max_flood_wait, deadline, policy, expected_unique_id)
        async with aclosing(stream):
            while True:
                # Reset before yield so closing from another context cannot raise ValueError.
                token = _active_stream_flood_policy.set(policy)
                try:
                    chunk = await anext(stream)
                except StopAsyncIteration:
                    return
                finally:
                    _active_stream_flood_policy.reset(token)
                yield chunk

    async def _stream_file_with_policy(
        self,
        media_ref: int | Message,
        offset: int,
        limit: int,
        budget: FloodBudget,
        max_flood_wait: float | None,
        deadline: Deadline | None,
        policy: _StreamFloodPolicy,
        expected_unique_id: str | None,
    ) -> AsyncGenerator[bytes]:
        chunk_offset = offset // CHUNK_SIZE
        chunk_limit = 0
        if limit > 0:
            chunk_limit = ((offset % CHUNK_SIZE) + limit + CHUNK_SIZE - 1) // CHUNK_SIZE

        def flood_cap() -> float | None:
            return policy.cap()

        if isinstance(media_ref, int):
            target = await self.get_message(
                media_ref, budget, max_flood_wait=max_flood_wait, deadline=deadline)
            raw_id = media_ref
        else:
            target = media_ref
            raw_id = getattr(target, "id", None)
        refresh_id = raw_id if isinstance(raw_id, int) and not isinstance(raw_id, bool) else None
        unique_id = get_uniqid(target)
        if expected_unique_id is not None and unique_id != expected_unique_id:
            self._evict_message(refresh_id)
            raise FileNotFound(f"Media changed for message {raw_id}")

        last_error: Exception | None = None
        file_ref_retries = 0

        while True:
            yielded_chunks = 0
            try:
                async with aclosing(
                    self.client.stream_media(target, offset=chunk_offset, limit=chunk_limit)
                ) as stream:
                    async for chunk in stream:
                        policy.started_stream = True
                        yielded_chunks += 1
                        # Limits apply per stall, not per download: long streams outlive many.
                        budget.reset()
                        file_ref_retries = 0
                        yield chunk
                return
            except FLOOD_WAIT_ERRORS as e:
                chunk_offset, chunk_limit, done = _advance_window(
                    chunk_offset, chunk_limit, yielded_chunks
                )
                if done:
                    return
                await _wait_for_flood(e, budget, "stream_file", flood_cap())
                if deadline is not None and not policy.started_stream and deadline.remaining() <= 0:
                    raise StreamThrottled(flood_wait_seconds(e)) from e
            except FILE_REFERENCE_ERRORS as e:
                chunk_offset, chunk_limit, done = _advance_window(
                    chunk_offset, chunk_limit, yielded_chunks
                )
                if refresh_id is not None:
                    self._evict_message(refresh_id)
                if done:
                    return
                if refresh_id is not None and file_ref_retries < MAX_FILE_REF_RETRIES:
                    file_ref_retries += 1
                    logger.debug(f"{type(e).__name__}: refreshing message {refresh_id}")
                    refreshed = await self.get_message(
                        refresh_id, budget, max_flood_wait=max_flood_wait,
                        deadline=None if policy.started_stream else deadline)
                    if get_uniqid(refreshed) != unique_id:
                        self._evict_message(refresh_id)
                        raise FileNotFound(
                            f"Media changed during stream for message {refresh_id}"
                        ) from e
                    target = refreshed
                    continue
                raise StreamRetryable(2, "Telegram file reference kept expiring") from e
            except StreamThrottled:
                raise
            except Exception as e:
                last_error = e
                logger.debug(f"Error streaming media: {e}", exc_info=True)
                if isinstance(e, _MESSAGE_CACHE_INVALID_ERRORS):
                    self._evict_message(refresh_id)
                if policy.started_stream:
                    raise
                if isinstance(e, RETRYABLE_STREAM_ERRORS) and not isinstance(e, MessageIdInvalid):
                    raise StreamRetryable(2, f"Telegram did not answer ({type(e).__name__})") from e
                break

        raise FileNotFound(f"Unable to stream file: {last_error}") from last_error

    def get_file_info_sync(self, message: Message) -> dict[str, Any]:
        media = get_media(message)
        if not media:
            return {"message_id": message.id, "error": "No media"}

        media_type = type(media).__name__.lower()
        unique_id = getattr(media, 'file_unique_id', None)
        mime_type = optional_mime_from_media(media)
        file_name = default_media_name(
            getattr(media, 'file_name', None),
            mime_type,
            unique_id,
            message_id=message.id,
            fallback_ext=extension_from_media_name(media_type),
        )

        return {
            "message_id": message.id,
            "file_size": getattr(media, 'file_size', 0) or 0,
            "file_name": file_name,
            "mime_type": mime_type,
            "unique_id": unique_id,
            "media_type": media_type
        }

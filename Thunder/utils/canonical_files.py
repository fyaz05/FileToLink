"""Canonical file records, cache, and duplicate-ingest protection."""

import asyncio
import datetime
import hashlib
from collections import OrderedDict
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

from pymongo.errors import DuplicateKeyError, PyMongoError
from pyrogram.types import Message

from Thunder.bot import StreamBot
from Thunder.utils.database import db
from Thunder.utils.file_properties import fetch_message, get_fname, get_media, get_uniqid, mime_from_media
from Thunder.utils.flood_wait import (
    DEFAULT_MAX_FLOOD_WAIT_SECONDS,
    FLOOD_WAIT_ERRORS,
    Deadline,
    with_flood_retry,
)
from Thunder.utils.logger import logger
from Thunder.vars import Var

PUBLIC_HASH_LENGTH = 20
_CACHE_TTL_SECONDS = 600
_CACHE_MAX_ITEMS = 4096
# Metadata records are cached per process. A replaced record can stay visible to
# another process for up to _CACHE_TTL_SECONDS without reuse; successful reuse
# refreshes the entry's expiry. Single-process deployments invalidate in-process
# on replacement.
_INGEST_CLAIM_TTL_SECONDS = 60
_INGEST_CLAIM_WAIT_SECONDS = 15
_INGEST_CLAIM_POLL_SECONDS = 0.5
_MAX_INGEST_RETRIES = 10
_CACHE_PRUNE_INTERVAL = 50

_cache_by_unique_id: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()
_cache_by_hash: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()
_cache_by_message_id: OrderedDict[int, tuple[float, dict[str, Any]]] = OrderedDict()

_upload_locks: dict[str, asyncio.Lock] = {}
_upload_lock_counts: dict[str, int] = {}
_upload_locks_guard = asyncio.Lock()
_insert_counter: int = 0
_pending_touches: dict[str, tuple[dict[str, Any], bool]] = {}
_flush_task: asyncio.Task | None = None
_FLUSH_DELAY_SECONDS = 10


def build_public_hash(file_unique_id: str) -> str:
    return hashlib.sha256(file_unique_id.encode("utf-8")).hexdigest()[:PUBLIC_HASH_LENGTH]


def build_file_record(
    stored_message: Message,
    *,
    source_chat_id: int | None = None,
    source_message_id: int | None = None
) -> dict[str, Any] | None:
    media = get_media(stored_message)
    file_unique_id = get_uniqid(stored_message)
    if not media or not file_unique_id:
        return None

    now = datetime.datetime.now(datetime.UTC)
    return {
        "file_unique_id": file_unique_id,
        "public_hash": build_public_hash(file_unique_id),
        "canonical_message_id": stored_message.id,
        "file_name": get_fname(stored_message),
        "mime_type": mime_from_media(media),
        "file_size": getattr(media, "file_size", 0) or 0,
        "media_type": type(media).__name__.lower(),
        "first_source_chat_id": source_chat_id,
        "first_source_message_id": source_message_id,
        "created_at": now,
        "updated_at": _utc_now_ms(),
        "last_seen_at": now,
        "seen_count": 1,
        "reuse_count": 0
    }


def _prune_cache(cache: OrderedDict[Any, tuple[float, dict[str, Any]]]) -> None:
    now = asyncio.get_running_loop().time()
    expired_keys = [key for key, (ts, _) in cache.items() if now - ts > _CACHE_TTL_SECONDS]
    for key in expired_keys:
        cache.pop(key, None)
    while len(cache) > _CACHE_MAX_ITEMS:
        cache.popitem(last=False)


def _cache_get(
    cache: OrderedDict[Any, tuple[float, dict[str, Any]]],
    key: Any
) -> dict[str, Any] | None:
    if key not in cache:
        return None
    ts, value = cache[key]
    now = asyncio.get_running_loop().time()
    if now - ts > _CACHE_TTL_SECONDS:
        cache.pop(key, None)
        return None
    cache.move_to_end(key)
    return value


_EPOCH = datetime.datetime.min.replace(tzinfo=datetime.UTC)


def _normalize_updated_at(value: Any) -> datetime.datetime:
    if not isinstance(value, datetime.datetime):
        return _EPOCH
    return value if value.tzinfo is not None else value.replace(tzinfo=datetime.UTC)


def _record_updated_at(record: dict[str, Any]) -> datetime.datetime:
    return _normalize_updated_at(record.get("updated_at"))


def _utc_now_ms() -> datetime.datetime:
    now = datetime.datetime.now(datetime.UTC)
    return now.replace(microsecond=(now.microsecond // 1000) * 1000)


def _next_updated_at(previous: Any) -> datetime.datetime:
    candidate = _utc_now_ms()
    previous_at = _normalize_updated_at(previous)
    if candidate <= previous_at:
        candidate = previous_at + datetime.timedelta(milliseconds=1)
    return candidate


def _live_cached_entry(
    cache: OrderedDict[Any, tuple[float, dict[str, Any]]],
    key: Any,
    now: float,
) -> tuple[float, dict[str, Any]] | None:
    cached = cache.get(key)
    if cached is None:
        return None
    ts, record = cached
    if now - ts > _CACHE_TTL_SECONDS:
        cache.pop(key, None)
        return None
    return cached


def _live_cached_record(
    cache: OrderedDict[Any, tuple[float, dict[str, Any]]],
    key: Any,
    now: float,
) -> dict[str, Any] | None:
    entry = _live_cached_entry(cache, key, now)
    return entry[1] if entry is not None else None


def _is_newer_record(current: dict[str, Any], incoming: dict[str, Any]) -> bool:
    current_ts = _record_updated_at(current)
    incoming_ts = _record_updated_at(incoming)
    if current_ts != incoming_ts:
        return current_ts > incoming_ts
    # Channel message IDs increase with every new message, so a replacement
    # with an equal timestamp has the higher ID.
    current_id = current.get("canonical_message_id")
    incoming_id = incoming.get("canonical_message_id")
    if isinstance(current_id, int) and isinstance(incoming_id, int) and current_id != incoming_id:
        return current_id > incoming_id
    return False


def _repopulate_siblings(record: dict[str, Any], ts: float, now: float) -> None:
    for cache, key in (
        (_cache_by_unique_id, record.get("file_unique_id")),
        (_cache_by_hash, record.get("public_hash")),
        (_cache_by_message_id, record.get("canonical_message_id")),
    ):
        if key is None:
            continue
        cached = cache.get(key)
        if cached is not None:
            existing_ts, existing = cached
            if now - existing_ts <= _CACHE_TTL_SECONDS and (
                existing is record or _is_newer_record(existing, record)
            ):
                continue
        cache[key] = (ts, record)


def _remember(record: dict[str, Any]) -> dict[str, Any]:
    global _insert_counter
    now = asyncio.get_running_loop().time()
    file_unique_id = record.get("file_unique_id")
    public_hash = record.get("public_hash")
    canonical_message_id = record.get("canonical_message_id")

    current_entry = None
    for cache, key in (
        (_cache_by_unique_id, file_unique_id),
        (_cache_by_hash, public_hash),
    ):
        if key is None:
            continue
        entry = _live_cached_entry(cache, key, now)
        if entry is not None and (
            current_entry is None or _is_newer_record(entry[1], current_entry[1])
        ):
            current_entry = entry
    if current_entry is not None and current_entry[1] is not record:
        current_ts, current = current_entry
        if _is_newer_record(current, record):
            _repopulate_siblings(current, current_ts, now)
            return current
        previous_message_id = current.get("canonical_message_id")
        if previous_message_id is not None and previous_message_id != canonical_message_id:
            _cache_by_message_id.pop(previous_message_id, None)

    _insert_counter += 1
    should_prune = (_insert_counter % _CACHE_PRUNE_INTERVAL == 0)

    if file_unique_id:
        _cache_by_unique_id[file_unique_id] = (now, record)
        _cache_by_unique_id.move_to_end(file_unique_id)
        if should_prune:
            _prune_cache(_cache_by_unique_id)
    if public_hash:
        _cache_by_hash[public_hash] = (now, record)
        _cache_by_hash.move_to_end(public_hash)
        if should_prune:
            _prune_cache(_cache_by_hash)
    if canonical_message_id is not None:
        _cache_by_message_id[canonical_message_id] = (now, record)
        _cache_by_message_id.move_to_end(canonical_message_id)
        if should_prune:
            _prune_cache(_cache_by_message_id)
    return record


def _forget(record: dict[str, Any]) -> None:
    file_unique_id = record.get("file_unique_id")
    public_hash = record.get("public_hash")
    canonical_message_id = record.get("canonical_message_id")

    def matches(cache, key) -> bool:
        cached = cache.get(key)
        if cached is None:
            return False
        cached_record = cached[1]
        return cached_record is record or (
            canonical_message_id is not None
            and cached_record.get("canonical_message_id") == canonical_message_id
        )

    if file_unique_id and matches(_cache_by_unique_id, file_unique_id):
        _cache_by_unique_id.pop(file_unique_id, None)
    if public_hash and matches(_cache_by_hash, public_hash):
        _cache_by_hash.pop(public_hash, None)
    if canonical_message_id is not None and matches(_cache_by_message_id, canonical_message_id):
        _cache_by_message_id.pop(canonical_message_id, None)


async def get_file_by_unique_id(file_unique_id: str) -> dict[str, Any] | None:
    cached = _cache_get(_cache_by_unique_id, file_unique_id)
    if cached:
        return cached
    record = await db.get_file_by_unique_id(file_unique_id)
    return _remember(record) if record else None


async def get_file_by_hash(public_hash: str) -> dict[str, Any] | None:
    cached = _cache_get(_cache_by_hash, public_hash)
    if cached:
        return cached
    record = await db.get_file_by_hash(public_hash)
    return _remember(record) if record else None


async def get_file_by_message_id(canonical_message_id: int) -> dict[str, Any] | None:
    cached = _cache_get(_cache_by_message_id, canonical_message_id)
    if cached:
        return cached
    record = await db.get_file_by_message_id(canonical_message_id)
    return _remember(record) if record else None


async def touch_file_record(record: dict[str, Any], *, reused: bool = False) -> None:
    if not record.get("public_hash"):
        return
    record["last_seen_at"] = datetime.datetime.now(datetime.UTC)
    record["seen_count"] = int(record.get("seen_count", 0)) + 1
    if reused:
        record["reuse_count"] = int(record.get("reuse_count", 0)) + 1
    _remember(record)
    await db.touch_file_record(record["public_hash"], reused=reused, raise_on_error=True)


async def _flush_touch_items() -> None:
    # Pop one at a time: a cancellation mid-flush must leave the rest queued
    # for the final drain instead of dropping the whole batch.
    while _pending_touches:
        public_hash, (_record, reused) = next(iter(_pending_touches.items()))
        _pending_touches.pop(public_hash, None)
        try:
            await db.touch_file_record(public_hash, reused=reused)
        except asyncio.CancelledError:
            # The write may not have been applied; keep the touch accounted for
            # and merge the flags like schedule_touch_file_record does.
            queued = _pending_touches.get(public_hash)
            if queued is not None:
                _pending_touches[public_hash] = (queued[0], queued[1] or reused)
            else:
                _pending_touches[public_hash] = (_record, reused)
            raise
        except Exception as e:
            logger.error(f"Failed to flush touch for {public_hash}: {e}", exc_info=True)


async def _flush_pending_touches() -> None:
    global _flush_task
    flushed = False
    try:
        await asyncio.sleep(_FLUSH_DELAY_SECONDS)
        await _flush_touch_items()
        flushed = True
    except asyncio.CancelledError:
        pass
    finally:
        if not flushed:
            await _flush_touch_items()
        _flush_task = None


def schedule_touch_file_record(record: dict[str, Any], *, reused: bool = False) -> None:
    global _flush_task
    if not record.get("public_hash"):
        return

    record["last_seen_at"] = datetime.datetime.now(datetime.UTC)
    record["seen_count"] = int(record.get("seen_count", 0)) + 1
    if reused:
        record["reuse_count"] = int(record.get("reuse_count", 0)) + 1
    _remember(record)

    public_hash = record["public_hash"]
    if public_hash in _pending_touches:
        _, existing_reused = _pending_touches[public_hash]
        _pending_touches[public_hash] = (record, existing_reused or reused)
    else:
        _pending_touches[public_hash] = (record, reused)

    if _flush_task is None or _flush_task.done():
        _flush_task = asyncio.create_task(_flush_pending_touches())


async def drain_background_touch_tasks() -> None:
    global _flush_task
    task = _flush_task
    _flush_task = None
    if task and not task.done():
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                # The drain itself was cancelled (shutdown deadline): stop now
                # and let the unprocessed touches stay queued.
                raise

    await _flush_touch_items()


async def _fetch_canonical_message(record: dict[str, Any]) -> Message | None:
    canonical_message_id = record.get("canonical_message_id")
    if canonical_message_id is None:
        return None

    try:
        deadline = Deadline(Var.OPERATION_SETUP_DEADLINE)
        message = await with_flood_retry(
            lambda: fetch_message(
                StreamBot, int(Var.BIN_CHANNEL), int(canonical_message_id),
                deadline=deadline),
            max_wait=DEFAULT_MAX_FLOOD_WAIT_SECONDS,
            deadline=deadline,
        )
    except Exception as e:
        logger.warning(
            f"Error fetching canonical message {canonical_message_id}: {e}",
            exc_info=True
        )
        raise

    if not message or not message.media:
        return None
    return message


async def _is_canonical_record_valid(record: dict[str, Any], file_unique_id: str) -> bool:
    message = await _fetch_canonical_message(record)
    return bool(message and get_uniqid(message) == file_unique_id)


async def _get_reusable_canonical_record(
    file_unique_id: str
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, bool]:
    """Return (reusable_record, stale_record, throttled)."""
    existing = await get_file_by_unique_id(file_unique_id)
    if not existing:
        return None, None, False

    try:
        is_valid = await _is_canonical_record_valid(existing, file_unique_id)
    except (*FLOOD_WAIT_ERRORS, TimeoutError) as e:
        # Validation could not finish, so the BIN message is unconfirmed.
        # Return a distinguishable "throttled" outcome; callers must not serve
        # this record as a confirmed reuse or copy the media again.
        logger.warning(
            f"Canonical validation could not finish for {file_unique_id}: {type(e).__name__}",
        )
        return None, None, True
    except Exception as e:
        logger.warning(
            f"Falling back to BIN re-copy for {file_unique_id} after canonical validation failed: {e}",
            exc_info=True
        )
        is_valid = False

    if is_valid:
        return existing, None, False

    _forget(existing)
    return None, existing, False


async def _wait_for_other_worker_canonical_record(file_unique_id: str) -> dict[str, Any] | None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _INGEST_CLAIM_WAIT_SECONDS

    while loop.time() < deadline:
        reusable_record, _, throttled = await _get_reusable_canonical_record(file_unique_id)
        if throttled:
            return None
        if reusable_record:
            return reusable_record

        if not await db.is_file_ingest_claim_active(file_unique_id):
            break

        await asyncio.sleep(_INGEST_CLAIM_POLL_SECONDS)

    return None


async def _safe_competing_record(file_unique_id: str) -> dict[str, Any] | None:
    """A failed competing-record lookup must not cost an already-uploaded copy."""
    try:
        return await _wait_for_other_worker_canonical_record(file_unique_id)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.warning(
            f"Could not look up a competing canonical record for {file_unique_id}: "
            f"{type(e).__name__}")
        return None


async def _recover_ambiguous_write(
    file_unique_id: str,
    stored_message: Message | None,
    previous_record: dict[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, Message | None, bool] | None:
    """Resolve a record write whose outcome is unknown; None when it cannot be.

    A timed-out write may still have committed. Re-reading by unique id tells
    "our copy is canonical" apart from "another worker won" without copying again.
    """
    try:
        existing = await db.get_file_by_unique_id(file_unique_id, primary=True)
    except Exception as e:
        logger.error(
            f"Could not verify canonical write for {file_unique_id}: {e}", exc_info=True)
        return None
    if not existing:
        return None
    if stored_message is not None and existing.get("canonical_message_id") == stored_message.id:
        # The write landed after all; the stored copy is the canonical message.
        _remember(existing)
        return existing, None, False
    if (previous_record is not None
            and existing.get("canonical_message_id") == previous_record.get("canonical_message_id")):
        # The replacement did not commit: the stale record is still stored.
        # Keep the new copy so the caller can serve it instead of the dead one.
        return None
    # Only authorize deleting our copy if the other record still resolves to
    # this file; a dead canonical message must not displace a valid copy.
    try:
        still_valid = await _is_canonical_record_valid(existing, file_unique_id)
    except Exception as e:
        logger.error(
            f"Could not validate the other canonical record for {file_unique_id}: {e}",
            exc_info=True)
        return None
    if not still_valid:
        logger.warning(f"Other canonical record for {file_unique_id} is stale; keeping our copy")
        return None
    schedule_touch_file_record(existing, reused=previous_record is not None)
    # Only a conditional replacement (previous_record set) is a compare-and-
    # swap. An ambiguous insert may have raced another worker when indexes are
    # absent, so keep our uploaded copy and never authorize deleting it.
    return existing, stored_message, previous_record is not None


def _merge_replacement_record(
    existing: dict[str, Any],
    refreshed: dict[str, Any]
) -> dict[str, Any]:
    refreshed["created_at"] = existing.get("created_at", refreshed["created_at"])
    refreshed["updated_at"] = _next_updated_at(existing.get("updated_at"))
    refreshed["seen_count"] = int(existing.get("seen_count", 0)) + 1
    refreshed["reuse_count"] = int(existing.get("reuse_count", 0))
    refreshed["first_source_chat_id"] = existing.get(
        "first_source_chat_id",
        refreshed.get("first_source_chat_id")
    )
    refreshed["first_source_message_id"] = existing.get(
        "first_source_message_id",
        refreshed.get("first_source_message_id")
    )
    return refreshed


@asynccontextmanager
async def file_ingest_lock(file_unique_id: str):
    async with _upload_locks_guard:
        lock = _upload_locks.get(file_unique_id)
        if lock is None:
            lock = asyncio.Lock()
            _upload_locks[file_unique_id] = lock
            _upload_lock_counts[file_unique_id] = 0
        _upload_lock_counts[file_unique_id] += 1

    acquired = False
    try:
        await lock.acquire()
        acquired = True
        yield
    finally:
        if acquired:
            lock.release()
        async with _upload_locks_guard:
            remaining = _upload_lock_counts.get(file_unique_id, 1) - 1
            if remaining <= 0:
                _upload_lock_counts.pop(file_unique_id, None)
                _upload_locks.pop(file_unique_id, None)
            else:
                _upload_lock_counts[file_unique_id] = remaining


@asynccontextmanager
async def _maintain_ingest_claim(
    file_unique_id: str,
    owner_token: str,
    ttl_seconds: int,
) -> AsyncGenerator[Callable[[], Awaitable[bool]]]:
    """Keep a live distributed claim fresh until the protected work finishes."""
    stop = asyncio.Event()
    lost = asyncio.Event()
    renew_lock = asyncio.Lock()
    interval = max(ttl_seconds / 3, 0.001)

    async def renew() -> bool:
        async with renew_lock:
            if lost.is_set():
                return False
            try:
                still_owned = await db.renew_file_ingest_claim(
                    file_unique_id,
                    owner_token,
                    ttl_seconds=ttl_seconds,
                )
            except Exception as e:
                logger.error(
                    f"Error maintaining ingest claim for {file_unique_id}: {e}", exc_info=True)
                still_owned = False
            if not still_owned:
                lost.set()
            return still_owned

    async def renew_loop() -> None:
        while True:
            try:
                stopped = await asyncio.wait_for(stop.wait(), timeout=interval)
            except TimeoutError:
                stopped = False
            if stopped:
                return
            if not await renew():
                return

    task = asyncio.create_task(renew_loop(), name="ingest_claim_renewal")
    try:
        yield renew
    finally:
        stop.set()
        # Do not cancel an in-flight renewal: a cancelled PyMongo operation is a
        # fatal interrupt for its connections. Wait for the CSOT-bounded call
        # to finish, then propagate any cancellation of this caller.
        cancelled = False
        while not task.done():
            try:
                await task
            except asyncio.CancelledError:
                cancelled = True
        if cancelled:
            raise asyncio.CancelledError


async def get_or_create_canonical_file(
    source_message: Message,
    copy_media: Callable[[Message], Awaitable[Message | None]]
) -> tuple[dict[str, Any] | None, Message | None, bool]:
    file_unique_id = get_uniqid(source_message)
    if not file_unique_id:
        return None, None, False

    async with file_ingest_lock(file_unique_id):
        for _attempt in range(_MAX_INGEST_RETRIES):
            if _attempt > 0:
                await asyncio.sleep(min(0.5 * (2 ** (_attempt - 1)), 5.0))

            reusable_record, stale_record, throttled = await _get_reusable_canonical_record(file_unique_id)
            if throttled:
                # Unconfirmed record: callers must not serve it or copy again.
                return None, None, True
            if reusable_record:
                schedule_touch_file_record(reusable_record, reused=True)
                return reusable_record, None, True

            claim_acquired, owner_token = await db.acquire_file_ingest_claim(
                file_unique_id,
                ttl_seconds=_INGEST_CLAIM_TTL_SECONDS
            )
            if not claim_acquired:
                reusable_record = await _safe_competing_record(file_unique_id)
                if reusable_record:
                    schedule_touch_file_record(reusable_record, reused=True)
                    return reusable_record, None, True
                continue
            # An acquired lease always carries a token; if one ever did not,
            # an empty token would make release match nothing (TTL cleans up).
            claim_token = owner_token or ""

            try:
                async with _maintain_ingest_claim(
                    file_unique_id,
                    claim_token,
                    _INGEST_CLAIM_TTL_SECONDS,
                ) as renew_claim:
                    reusable_record, stale_record, throttled = await _get_reusable_canonical_record(file_unique_id)
                    if throttled:
                        # Unconfirmed record: callers must not serve it or copy again.
                        return None, None, True
                    if reusable_record:
                        schedule_touch_file_record(reusable_record, reused=True)
                        return reusable_record, None, True

                    # Validation can take longer than the lease; renew before copying.
                    if not await renew_claim():
                        continue

                    stored_message = await copy_media(source_message)
                    claim_owned = await renew_claim()
                    if not stored_message:
                        if not claim_owned:
                            reusable_record = await _safe_competing_record(file_unique_id)
                            if reusable_record:
                                schedule_touch_file_record(reusable_record, reused=True)
                                return reusable_record, None, True
                            continue
                        return None, None, False

                    # A stale owner must not publish a canonical record after takeover.
                    if not claim_owned:
                        reusable_record = await _safe_competing_record(file_unique_id)
                        if reusable_record:
                            schedule_touch_file_record(reusable_record, reused=True)
                            return reusable_record, stored_message, True
                        return None, stored_message, False

                    record = build_file_record(
                        stored_message,
                        source_chat_id=source_message.chat.id if source_message.chat else None,
                        source_message_id=source_message.id
                    )
                    if not record:
                        return None, stored_message, False

                    try:
                        if stale_record:
                            record = _merge_replacement_record(stale_record, record)
                            replaced = await db.replace_file_record(
                                record,
                                expected_canonical_message_id=stale_record.get("canonical_message_id"),
                            )
                            if not replaced:
                                # Another worker committed a different record first.
                                recovered = await _recover_ambiguous_write(
                                    file_unique_id, stored_message, stale_record)
                                if recovered is not None:
                                    return recovered
                                return None, stored_message, False
                            _forget(stale_record)
                        else:
                            await db.create_file_record(record)
                        _remember(record)
                        return record, stored_message, False
                    except DuplicateKeyError:
                        reusable_record = await _safe_competing_record(file_unique_id)
                        if reusable_record:
                            schedule_touch_file_record(reusable_record, reused=True)
                            return reusable_record, stored_message, True
                        if stored_message:
                            try:
                                await stored_message.delete()
                            except Exception as e:
                                logger.warning(
                                    f"Failed to delete stored message {stored_message.id} in BIN_CHANNEL: {e}",
                                    exc_info=True,
                                )
                        raise
                    except Exception as e:
                        if isinstance(e, PyMongoError) and e.timeout:
                            # The write may have committed before the CSOT expiry.
                            # If it did not, the stored copy stays orphaned rather
                            # than risk deleting the real canonical message.
                            recovered = await _recover_ambiguous_write(
                                file_unique_id, stored_message, stale_record)
                            if recovered is not None:
                                return recovered
                        logger.error(f"Error creating canonical file for {file_unique_id}: {e}", exc_info=True)
                        return None, stored_message, False
            finally:
                await db.release_file_ingest_claim(file_unique_id, claim_token)

        logger.error(f"Max ingest retries ({_MAX_INGEST_RETRIES}) exhausted for {file_unique_id}")
        return None, None, False

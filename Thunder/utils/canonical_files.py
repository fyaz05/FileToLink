"""Canonical file records, cache, and duplicate-ingest protection."""

import asyncio
import datetime
import hashlib
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

from pymongo.errors import DuplicateKeyError
from pyrogram.types import Message

from Thunder.bot import StreamBot
from Thunder.utils.database import db
from Thunder.utils.file_properties import fetch_message, get_fname, get_media, get_uniqid, mime_from_media
from Thunder.utils.flood_wait import FLOOD_WAIT_ERRORS, with_flood_retry
from Thunder.utils.logger import logger
from Thunder.vars import Var

PUBLIC_HASH_LENGTH = 20
_CACHE_TTL_SECONDS = 600
_CACHE_MAX_ITEMS = 4096
_INGEST_CLAIM_TTL_SECONDS = 60
_INGEST_CLAIM_RENEW_SECONDS = _INGEST_CLAIM_TTL_SECONDS / 3
_INGEST_CLAIM_WAIT_SECONDS = 15
_INGEST_CLAIM_MISS_POLLS = 2
_CLAIM_RENEWER_JOIN_SECONDS = 1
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


def _remember(record: dict[str, Any]) -> dict[str, Any]:
    global _insert_counter
    now = asyncio.get_running_loop().time()
    file_unique_id = record.get("file_unique_id")
    public_hash = record.get("public_hash")
    canonical_message_id = record.get("canonical_message_id")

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

    if file_unique_id:
        _cache_by_unique_id.pop(file_unique_id, None)
    if public_hash:
        _cache_by_hash.pop(public_hash, None)
    if canonical_message_id is not None:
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
    if not _pending_touches:
        return
    items = list(_pending_touches.items())
    _pending_touches.clear()
    for public_hash, (_record, reused) in items:
        try:
            await db.touch_file_record(public_hash, reused=reused)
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
            pass

    await _flush_touch_items()


async def _fetch_canonical_message(record: dict[str, Any]) -> Message | None:
    canonical_message_id = record.get("canonical_message_id")
    if canonical_message_id is None:
        return None

    try:
        message = await with_flood_retry(
            lambda: fetch_message(StreamBot, int(Var.BIN_CHANNEL), int(canonical_message_id))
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
    except FLOOD_WAIT_ERRORS as e:
        logger.warning(
            f"Canonical validation throttled for {file_unique_id}; preserving existing record: {e}",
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


async def _wait_for_other_worker_canonical_record(
    file_unique_id: str,
    *,
    exclude_owner: str | None = None
) -> dict[str, Any] | None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _INGEST_CLAIM_WAIT_SECONDS
    misses = 0

    while loop.time() < deadline:
        reusable_record, _, throttled = await _get_reusable_canonical_record(file_unique_id)
        if reusable_record:
            return reusable_record
        if throttled:
            return None

        if await db.is_file_ingest_claim_active(
                file_unique_id, exclude_owner=exclude_owner):
            misses = 0
        else:
            # A failed read and a miss look alike, so retry once before
            # declaring that no competing worker will publish a record.
            misses += 1
            if misses >= _INGEST_CLAIM_MISS_POLLS:
                break

        await asyncio.sleep(_INGEST_CLAIM_POLL_SECONDS)

    return None


def _merge_replacement_record(
    existing: dict[str, Any],
    refreshed: dict[str, Any]
) -> dict[str, Any]:
    refreshed["created_at"] = existing.get("created_at", refreshed["created_at"])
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


async def _renew_claim_loop(
    file_unique_id: str,
    owner: str,
    stop: asyncio.Event,
    interval: float = _INGEST_CLAIM_RENEW_SECONDS
) -> None:
    """Keep a claim alive until stopped or taken over."""
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
            return
        except TimeoutError:
            pass

        try:
            renewed = await db.renew_file_ingest_claim(
                file_unique_id, owner, ttl_seconds=_INGEST_CLAIM_TTL_SECONDS)
        except Exception as e:
            # Driver errors can embed the connection URI; log the type only.
            # The pre-write check is authoritative, so keep the lease alive
            # for the next tick instead of giving up on a transient error.
            logger.error(f"Failed to renew ingest claim for {file_unique_id}: {type(e).__name__}")
            continue
        if not renewed:
            return


@asynccontextmanager
async def _claim_guard(file_unique_id: str, owner: str):
    """Own a DB claim for the block and always release it."""
    stop = asyncio.Event()
    renewal = asyncio.create_task(
        _renew_claim_loop(file_unique_id, owner, stop),
        name=f"ingest_claim_renewal_{file_unique_id}",
    )
    try:
        yield
    finally:
        # Stop first: a cancellation during release must not leave the
        # renewer holding the claim for the process lifetime.
        stop.set()
        try:
            await db.release_file_ingest_claim(file_unique_id, owner)
        finally:
            # Never cancel a renewal: it may be inside a PyMongo call, and
            # cancelling one is a fatal interrupt for the driver. A bounded
            # wait is enough; a pending renewer exits after its call.
            done, _pending = await asyncio.wait({renewal}, timeout=_CLAIM_RENEWER_JOIN_SECONDS)
            if renewal in done and not renewal.cancelled():
                try:
                    renewal.result()
                except Exception as e:
                    logger.debug(f"Ingest claim renewer ended with {type(e).__name__}")


async def _claim_still_owned(file_unique_id: str, owner: str) -> bool | None:
    """Awaited ownership check: True owned, False taken over, None on error."""
    try:
        return await db.renew_file_ingest_claim(
            file_unique_id, owner, ttl_seconds=_INGEST_CLAIM_TTL_SECONDS)
    except Exception as e:
        logger.warning(f"Ingest claim renewal failed for {file_unique_id}: {type(e).__name__}")
        return None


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
                return None, None, False
            if reusable_record:
                schedule_touch_file_record(reusable_record, reused=True)
                return reusable_record, None, True

            claim_owner = await db.acquire_file_ingest_claim(
                file_unique_id,
                ttl_seconds=_INGEST_CLAIM_TTL_SECONDS
            )
            if claim_owner is None:
                reusable_record = await _wait_for_other_worker_canonical_record(file_unique_id)
                if reusable_record:
                    schedule_touch_file_record(reusable_record, reused=True)
                    return reusable_record, None, True
                continue

            async with _claim_guard(file_unique_id, claim_owner):
                reusable_record, stale_record, throttled = await _get_reusable_canonical_record(file_unique_id)
                if throttled:
                    return None, None, False
                if reusable_record:
                    schedule_touch_file_record(reusable_record, reused=True)
                    return reusable_record, None, True

                stored_message = await copy_media(source_message)
                if not stored_message:
                    return None, None, False

                record = build_file_record(
                    stored_message,
                    source_chat_id=source_message.chat.id if source_message.chat else None,
                    source_message_id=source_message.id
                )
                if not record:
                    return None, stored_message, False

                owned = await _claim_still_owned(file_unique_id, claim_owner)
                if owned is not True:
                    logger.warning(
                        f"Ingest claim lost for {file_unique_id}; skipping canonical write.")
                    if owned is False:
                        # The winner may already have published a record:
                        # reuse it and let the caller delete this copy.
                        try:
                            reusable_record = await _wait_for_other_worker_canonical_record(
                                file_unique_id)
                        except Exception as e:
                            logger.warning(
                                "Could not read the winning canonical record for "
                                f"{file_unique_id}: {type(e).__name__}")
                            reusable_record = None
                        if reusable_record:
                            schedule_touch_file_record(reusable_record, reused=True)
                            return reusable_record, stored_message, True
                    return None, stored_message, False

                try:
                    if stale_record:
                        record = _merge_replacement_record(stale_record, record)
                        await db.replace_file_record(record)
                    else:
                        await db.create_file_record(record)
                    _remember(record)
                    return record, stored_message, False
                except DuplicateKeyError:
                    reusable_record = await _wait_for_other_worker_canonical_record(
                        file_unique_id, exclude_owner=claim_owner)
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
                    logger.error(f"Error creating canonical file for {file_unique_id}: {e}", exc_info=True)
                    return None, stored_message, False

        logger.error(f"Max ingest retries ({_MAX_INGEST_RETRIES}) exhausted for {file_unique_id}")
        return None, None, False

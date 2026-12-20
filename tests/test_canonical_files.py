"""Canonical metadata cache invalidation."""
import asyncio
import datetime
from types import SimpleNamespace
from typing import cast

import bson
import pytest
from pymongo.errors import DuplicateKeyError
from pyrogram.errors import InternalServerError, ServiceUnavailable
from pyrogram.types import Message

from Thunder.utils import canonical_files

UID = "uid-1"
HASH = "0" * 20


def make_record(*, message_id=77, updated_at=datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)):
    record = {
        "file_unique_id": UID,
        "public_hash": HASH,
        "canonical_message_id": message_id,
        "file_name": "video.mp4",
        "mime_type": "video/mp4",
        "file_size": 1234,
        "created_at": datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC),
        "last_seen_at": datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC),
        "seen_count": 1,
        "reuse_count": 0,
    }
    if updated_at is not None:
        record["updated_at"] = updated_at
    return record


@pytest.fixture(autouse=True)
def clean_canonical_cache():
    def clear():
        canonical_files._cache_by_unique_id.clear()
        canonical_files._cache_by_hash.clear()
        canonical_files._cache_by_message_id.clear()
        canonical_files._pending_touches.clear()
        if canonical_files._flush_task is not None:
            canonical_files._flush_task.cancel()
            canonical_files._flush_task = None

    clear()
    yield
    clear()


async def test_replacing_a_record_evicts_the_old_message_id_key():
    old = make_record(message_id=77)
    new = make_record(message_id=88, updated_at=datetime.datetime(2026, 1, 2, tzinfo=datetime.UTC))

    canonical_files._remember(old)
    canonical_files._remember(new)

    assert canonical_files._cache_by_unique_id[UID][1] is new
    assert canonical_files._cache_by_hash[HASH][1] is new
    assert canonical_files._cache_by_message_id.get(77) is None
    assert canonical_files._cache_get(canonical_files._cache_by_message_id, 88) is new


async def test_late_old_lookup_does_not_roll_back_the_new_record():
    old = make_record(message_id=77)
    new = make_record(message_id=88, updated_at=datetime.datetime(2026, 1, 2, tzinfo=datetime.UTC))

    canonical_files._remember(old)
    canonical_files._remember(new)
    returned = canonical_files._remember(old)

    assert returned is new
    assert canonical_files._cache_by_unique_id[UID][1] is new
    assert canonical_files._cache_by_hash[HASH][1] is new
    assert canonical_files._cache_by_message_id.get(77) is None


async def test_legacy_record_without_updated_at_cannot_override_a_replacement():
    old = make_record(message_id=77, updated_at=None)
    new = make_record(message_id=88, updated_at=datetime.datetime(2026, 1, 2, tzinfo=datetime.UTC))

    canonical_files._remember(old)
    canonical_files._remember(new)
    assert canonical_files._remember(old) is new
    assert canonical_files._cache_by_hash[HASH][1] is new
    assert canonical_files._cache_by_message_id.get(77) is None


async def test_replaced_message_id_lookup_does_not_serve_the_old_record(monkeypatch):
    async def missing(_message_id):
        return None

    monkeypatch.setattr(canonical_files.db, "get_file_by_message_id", missing)
    old = make_record(message_id=77)
    new = make_record(message_id=88, updated_at=datetime.datetime(2026, 1, 2, tzinfo=datetime.UTC))
    canonical_files._remember(old)
    canonical_files._remember(new)

    assert await canonical_files.get_file_by_message_id(77) is None
    assert await canonical_files.get_file_by_hash(HASH) is new


async def test_forget_does_not_drop_a_newer_record():
    old = make_record(message_id=77)
    new = make_record(message_id=88, updated_at=datetime.datetime(2026, 1, 2, tzinfo=datetime.UTC))
    canonical_files._remember(old)
    canonical_files._remember(new)

    canonical_files._forget(old)

    assert canonical_files._cache_by_unique_id[UID][1] is new
    assert canonical_files._cache_by_hash[HASH][1] is new
    assert canonical_files._cache_get(canonical_files._cache_by_message_id, 88) is new


async def test_stale_record_recached_after_eviction_is_removed_on_replacement():
    old = make_record(message_id=77)
    new = make_record(message_id=88, updated_at=datetime.datetime(2026, 1, 2, tzinfo=datetime.UTC))
    canonical_files._remember(old)
    canonical_files._forget(old)
    canonical_files._remember(old)

    canonical_files._remember(new)

    assert canonical_files._cache_by_unique_id[UID][1] is new
    assert canonical_files._cache_by_hash[HASH][1] is new
    assert canonical_files._cache_by_message_id.get(77) is None


async def test_replacement_merge_advances_updated_at():
    existing = make_record(message_id=77)
    refreshed = make_record(message_id=88, updated_at=existing["updated_at"])

    merged = canonical_files._merge_replacement_record(existing, refreshed)

    assert merged["updated_at"] > existing["updated_at"]
    assert merged["updated_at"].microsecond % 1000 == 0


async def test_replacement_merge_advances_past_a_future_existing_timestamp():
    future = datetime.datetime(2030, 1, 1, tzinfo=datetime.UTC)
    existing = make_record(message_id=77, updated_at=future)
    refreshed = make_record(message_id=88, updated_at=future)

    merged = canonical_files._merge_replacement_record(existing, refreshed)

    assert merged["updated_at"] > future
    assert merged["updated_at"].microsecond % 1000 == 0


async def test_build_file_record_truncates_updated_at_to_milliseconds():
    msg = SimpleNamespace(
        id=1,
        document=SimpleNamespace(
            file_unique_id=UID, file_size=1234, file_name="video.mp4", mime_type="video/mp4"),
        audio=None, photo=None, sticker=None, animation=None, video=None, voice=None, video_note=None,
    )

    record = canonical_files.build_file_record(cast(Message, msg))

    assert record is not None
    assert record["updated_at"].microsecond % 1000 == 0


async def test_same_millisecond_replacement_cannot_be_rolled_back():
    stamp = datetime.datetime(2026, 1, 1, 0, 0, 0, 123000, tzinfo=datetime.UTC)
    existing = make_record(message_id=77, updated_at=stamp)
    refreshed = make_record(message_id=88, updated_at=stamp)
    merged = canonical_files._merge_replacement_record(existing, refreshed)

    canonical_files._remember(existing)
    canonical_files._remember(merged)

    assert canonical_files._remember(existing) is merged
    assert canonical_files._cache_by_hash[HASH][1] is merged
    assert canonical_files._cache_by_message_id.get(77) is None


async def test_expired_sibling_cache_entry_is_not_reused(monkeypatch):
    record = make_record(
        updated_at=datetime.datetime(2026, 1, 1, 0, 0, 0, 500999, tzinfo=datetime.UTC))
    canonical_files._remember(record)
    loop = asyncio.get_running_loop()
    expired = loop.time() - canonical_files._CACHE_TTL_SECONDS - 1
    canonical_files._cache_by_unique_id[UID] = (expired, record)
    canonical_files._cache_by_hash[HASH] = (expired, record)
    canonical_files._cache_by_message_id[77] = (expired, record)

    # BSON truncates to milliseconds and returns naive UTC.
    db_record = bson.decode(bson.encode(record))
    calls = []

    async def fake_get_by_hash(public_hash):
        calls.append(public_hash)
        return db_record

    monkeypatch.setattr(canonical_files.db, "get_file_by_hash", fake_get_by_hash)

    first = await canonical_files.get_file_by_hash(HASH)
    second = await canonical_files.get_file_by_hash(HASH)

    assert calls == [HASH]
    assert first is db_record
    assert second is db_record
    assert canonical_files._cache_by_hash[HASH][1] is db_record


async def test_equal_timestamp_replacement_cannot_be_rolled_back():
    stamp = datetime.datetime(2026, 1, 1, 0, 0, 0, 123000, tzinfo=datetime.UTC)
    old = make_record(message_id=77, updated_at=stamp)
    new = make_record(message_id=88, updated_at=stamp)
    canonical_files._remember(old)
    canonical_files._remember(new)

    assert canonical_files._remember(old) is new
    assert canonical_files._cache_by_hash[HASH][1] is new
    assert canonical_files._cache_by_message_id.get(77) is None


async def test_equal_timestamp_same_record_repopulates_evicted_sibling_cache(monkeypatch):
    record = make_record(updated_at=datetime.datetime(2026, 1, 1, 0, 0, 0, 123000, tzinfo=datetime.UTC))
    canonical_files._remember(record)
    canonical_files._cache_by_hash.pop(HASH, None)
    calls = []

    async def fake_get_by_hash(public_hash):
        calls.append(public_hash)
        return bson.decode(bson.encode(record))

    monkeypatch.setattr(canonical_files.db, "get_file_by_hash", fake_get_by_hash)

    await canonical_files.get_file_by_hash(HASH)
    await canonical_files.get_file_by_hash(HASH)

    assert calls == [HASH]
    assert HASH in canonical_files._cache_by_hash


async def test_older_incoming_record_repopulates_missing_hash_cache(monkeypatch):
    old = make_record(message_id=77)
    new = make_record(message_id=88, updated_at=datetime.datetime(2026, 1, 2, tzinfo=datetime.UTC))
    canonical_files._remember(new)
    original_ts = canonical_files._cache_by_unique_id[UID][0]
    canonical_files._cache_by_hash.pop(HASH, None)
    calls = []

    async def fake_get_by_hash(public_hash):
        calls.append(public_hash)
        return old

    monkeypatch.setattr(canonical_files.db, "get_file_by_hash", fake_get_by_hash)

    first = await canonical_files.get_file_by_hash(HASH)
    second = await canonical_files.get_file_by_hash(HASH)

    assert calls == [HASH]
    assert first is new
    assert second is new
    assert canonical_files._cache_by_hash[HASH] == (original_ts, new)
    assert canonical_files._cache_by_message_id.get(77) is None


async def test_pending_touches_flush_fifo(monkeypatch):
    calls = []

    async def fake_touch(public_hash, *, reused=False):
        calls.append((public_hash, reused))

    monkeypatch.setattr(canonical_files.db, "touch_file_record", fake_touch)
    for public_hash, reused in (("h1", False), ("h2", True), ("h3", False), ("h1", True)):
        canonical_files.schedule_touch_file_record({"public_hash": public_hash}, reused=reused)

    await canonical_files.drain_background_touch_tasks()

    assert calls == [("h1", True), ("h2", True), ("h3", False)]
    assert canonical_files._pending_touches == {}


async def test_flush_pending_touches_cancelled_mid_flush_keeps_remaining_items(monkeypatch):
    calls = []
    started = asyncio.Event()

    async def slow_touch(public_hash, *, reused=False):
        calls.append((public_hash, reused))
        if public_hash == "h1":
            started.set()
            await asyncio.Event().wait()

    monkeypatch.setattr(canonical_files, "_FLUSH_DELAY_SECONDS", 0)
    monkeypatch.setattr(canonical_files.db, "touch_file_record", slow_touch)
    canonical_files._pending_touches.update({"h1": True, "h2": False})

    task = asyncio.create_task(canonical_files._flush_pending_touches())
    canonical_files._flush_task = task
    await asyncio.wait_for(started.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert calls == [("h1", True)]
    assert list(canonical_files._pending_touches.items()) == [("h2", False), ("h1", True)]
    assert canonical_files._flush_task is None


def make_media_message(message_id: int = 10, *, on_delete=None):
    async def delete():
        if on_delete is not None:
            on_delete()

    return SimpleNamespace(
        id=message_id,
        chat=SimpleNamespace(id=20),
        delete=delete,
        document=SimpleNamespace(
            file_unique_id=UID,
            file_size=1234,
            file_name="video.mp4",
            mime_type="video/mp4",
        ),
        audio=None,
        photo=None,
        sticker=None,
        animation=None,
        video=None,
        voice=None,
        video_note=None,
    )


@pytest.mark.parametrize(
    "error",
    [
        InternalServerError("tg error"),
        ServiceUnavailable("tg down"),
        OSError("network reset"),
    ],
)
async def test_transient_validation_error_preserves_cached_record_without_recopy(monkeypatch, error):
    record = make_record(message_id=77)
    canonical_files._remember(record)

    async def failing_fetch(*_args, **_kwargs):
        raise error

    async def forbid_copy(_msg):
        raise AssertionError("must not re-copy when canonical validation is unconfirmed")

    monkeypatch.setattr(canonical_files, "fetch_message", failing_fetch)
    source = cast(Message, make_media_message(10))

    assert await canonical_files.get_or_create_canonical_file(source, forbid_copy) == (None, None, True)
    assert canonical_files._cache_by_unique_id[UID][1] is record
    assert canonical_files._cache_by_hash[HASH][1] is record


async def test_duplicate_key_preserves_stored_message_when_competing_record_unconfirmed(monkeypatch):
    deleted = []
    source = cast(Message, make_media_message(10))
    stored = cast(Message, make_media_message(99, on_delete=lambda: deleted.append(True)))

    async def missing(*_args, **_kwargs):
        return None

    async def acquire(_uid, ttl_seconds):
        return True, "token-1"

    async def renew(_uid, _token, ttl_seconds):
        return True

    async def release(_uid, _token):
        return None

    async def inactive(_uid):
        return False

    async def duplicate(_record):
        raise DuplicateKeyError("duplicate")

    async def fake_copy(_msg):
        return stored

    monkeypatch.setattr(canonical_files.db, "get_file_by_unique_id", missing)
    monkeypatch.setattr(canonical_files.db, "acquire_file_ingest_claim", acquire)
    monkeypatch.setattr(canonical_files.db, "renew_file_ingest_claim", renew)
    monkeypatch.setattr(canonical_files.db, "release_file_ingest_claim", release)
    monkeypatch.setattr(canonical_files.db, "is_file_ingest_claim_active", inactive)
    monkeypatch.setattr(canonical_files.db, "create_file_record", duplicate)

    result = await canonical_files.get_or_create_canonical_file(source, fake_copy)

    assert result == (None, stored, False)
    assert deleted == []


async def test_flush_pending_touches_cancelled_while_sleeping_propagates_without_flushing(monkeypatch):
    calls = []

    async def record_touch(public_hash, *, reused=False):
        calls.append((public_hash, reused))

    monkeypatch.setattr(canonical_files, "_FLUSH_DELAY_SECONDS", 60)
    monkeypatch.setattr(canonical_files.db, "touch_file_record", record_touch)
    canonical_files._pending_touches.update({"h1": True, "h2": False})

    task = asyncio.create_task(canonical_files._flush_pending_touches())
    canonical_files._flush_task = task
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert calls == []
    assert list(canonical_files._pending_touches.items()) == [("h1", True), ("h2", False)]
    assert canonical_files._flush_task is None


@pytest.mark.parametrize("delete_error", [None, RuntimeError("delete failed")])
async def test_duplicate_key_deletes_stored_message_when_competing_record_confirmed(
    monkeypatch, delete_error
):
    deleted = []
    competing = make_record(message_id=77)
    lookups = 0

    def on_delete():
        deleted.append(True)
        if delete_error is not None:
            raise delete_error

    source = cast(Message, make_media_message(10))
    stored = cast(Message, make_media_message(99, on_delete=on_delete))
    valid_msg_ns = make_media_message(77)
    valid_msg_ns.media = valid_msg_ns.document
    valid_msg = cast(Message, valid_msg_ns)

    async def get_record(*_args, **_kwargs):
        nonlocal lookups
        lookups += 1
        return None if lookups <= 2 else competing

    async def acquire(_uid, ttl_seconds):
        return True, "token-1"

    async def renew(_uid, _token, ttl_seconds):
        return True

    async def release(_uid, _token):
        return None

    async def duplicate(_record):
        raise DuplicateKeyError("duplicate")

    async def fake_copy(_msg):
        return stored

    async def fake_fetch(*_args, **_kwargs):
        return valid_msg

    monkeypatch.setattr(canonical_files.db, "get_file_by_unique_id", get_record)
    monkeypatch.setattr(canonical_files.db, "acquire_file_ingest_claim", acquire)
    monkeypatch.setattr(canonical_files.db, "renew_file_ingest_claim", renew)
    monkeypatch.setattr(canonical_files.db, "release_file_ingest_claim", release)
    monkeypatch.setattr(canonical_files.db, "create_file_record", duplicate)
    monkeypatch.setattr(canonical_files, "fetch_message", fake_fetch)

    result = await canonical_files.get_or_create_canonical_file(source, fake_copy)

    assert result == (competing, None, True)
    assert deleted == [True]

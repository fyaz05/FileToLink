"""Canonical metadata cache invalidation on record replacement."""
import asyncio
import datetime
from types import SimpleNamespace
from typing import cast

import bson
import pytest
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

    # MongoDB truncates datetimes to milliseconds and returns naive UTC.
    db_record = bson.decode(bson.encode(record))
    calls = []

    async def fake_get_by_hash(public_hash):
        calls.append(public_hash)
        return db_record

    monkeypatch.setattr(canonical_files.db, "get_file_by_hash", fake_get_by_hash)

    first = await canonical_files.get_file_by_hash(HASH)
    second = await canonical_files.get_file_by_hash(HASH)

    assert calls == [HASH], "the refreshed record must repopulate the hash cache"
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

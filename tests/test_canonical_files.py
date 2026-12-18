"""Canonical metadata cache invalidation on record replacement."""
import datetime

import pytest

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

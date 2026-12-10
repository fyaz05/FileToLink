"""Ingest-claim ownership: owner tokens, renewal, and stale-worker fencing."""
import asyncio
import datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest
from pymongo.errors import DuplicateKeyError

from Thunder.utils import canonical_files
from Thunder.utils.database import Database


def matches(document: dict, query: dict) -> bool:
    """Evaluate the Mongo operators the claim queries actually use."""
    for field, condition in query.items():
        if field == "$or":
            if not any(matches(document, sub) for sub in condition):
                return False
            continue
        value = document.get(field)
        if not isinstance(condition, dict):
            if value != condition:
                return False
            continue
        if "$gt" in condition and not (value is not None and value > condition["$gt"]):
            return False
        if "$lte" in condition and not (value is not None and value <= condition["$lte"]):
            return False
        if "$exists" in condition and (field in document) != condition["$exists"]:
            return False
        if "$ne" in condition and value == condition["$ne"]:
            return False
    return True


class FakeClaimCollection:
    """In-memory subset of AsyncCollection used by the claim API."""

    def __init__(self):
        self.docs: dict[str, dict] = {}

    async def insert_one(self, document):
        if document["_id"] in self.docs:
            raise DuplicateKeyError("duplicate claim")
        self.docs[document["_id"]] = dict(document)

    async def find_one_and_update(self, filter_, update, return_document=False):
        document = self.docs.get(filter_["_id"])
        if document is None or not matches(document, filter_):
            return None
        document.update(update["$set"])
        return dict(document)

    async def update_one(self, filter_, update):
        document = self.docs.get(filter_["_id"])
        if document is None or not matches(document, filter_):
            return SimpleNamespace(matched_count=0)
        for field, value in update.get("$set", {}).items():
            document[field] = value
        for field, value in update.get("$max", {}).items():
            if field not in document or value > document[field]:
                document[field] = value
        return SimpleNamespace(matched_count=1)

    async def delete_one(self, filter_):
        document = self.docs.get(filter_["_id"])
        if document is not None and matches(document, filter_):
            del self.docs[filter_["_id"]]
            return SimpleNamespace(deleted_count=1)
        return SimpleNamespace(deleted_count=0)

    async def find_one(self, query, projection=None):
        document = self.docs.get(query["_id"])
        if document is None or not matches(document, query):
            return None
        return dict(document)


def claim_database() -> tuple[Database, FakeClaimCollection]:
    database = Database.__new__(Database)
    collection = FakeClaimCollection()
    database.file_ingest_locks_col = cast(Any, collection)
    return database, collection


def expire(collection: FakeClaimCollection, file_unique_id: str) -> None:
    collection.docs[file_unique_id]["expires_at"] = (
        datetime.datetime.now(datetime.UTC) - datetime.timedelta(seconds=1))


class TestClaimOwnership:
    async def test_acquire_returns_an_owner_and_blocks_a_second_owner(self):
        database, collection = claim_database()

        owner = await database.acquire_file_ingest_claim("uid-1")

        assert owner
        assert collection.docs["uid-1"]["owner"] == owner
        assert await database.acquire_file_ingest_claim("uid-1") is None

    async def test_an_expired_claim_is_taken_over_with_a_new_owner(self):
        database, collection = claim_database()
        first = await database.acquire_file_ingest_claim("uid-1")
        expire(collection, "uid-1")

        second = await database.acquire_file_ingest_claim("uid-1")

        assert second
        assert second != first
        assert collection.docs["uid-1"]["owner"] == second

    async def test_a_legacy_claim_without_an_owner_is_taken_over(self):
        database, collection = claim_database()
        collection.docs["uid-1"] = {
            "_id": "uid-1",
            "expires_at": datetime.datetime.now(datetime.UTC) + datetime.timedelta(seconds=60),
        }

        assert await database.acquire_file_ingest_claim("uid-1") is None

        expire(collection, "uid-1")
        owner = await database.acquire_file_ingest_claim("uid-1")
        assert owner
        assert collection.docs["uid-1"]["owner"] == owner

    async def test_only_the_owner_can_renew(self):
        database, collection = claim_database()
        owner = await database.acquire_file_ingest_claim("uid-1")
        assert owner is not None
        before = collection.docs["uid-1"]["expires_at"]

        assert await database.renew_file_ingest_claim("uid-1", "someone-else") is False
        assert await database.renew_file_ingest_claim("uid-1", owner) is True
        assert collection.docs["uid-1"]["expires_at"] > before

    async def test_renew_never_shortens_a_lease(self):
        database, collection = claim_database()
        owner = await database.acquire_file_ingest_claim("uid-1")
        assert owner is not None
        far = datetime.datetime.now(datetime.UTC) + datetime.timedelta(hours=1)
        collection.docs["uid-1"]["expires_at"] = far

        assert await database.renew_file_ingest_claim("uid-1", owner) is True
        assert collection.docs["uid-1"]["expires_at"] == far

    async def test_claim_writes_stay_acknowledged_with_an_unacknowledged_uri(self):
        database = Database("mongodb://localhost:27017/test?w=0", "test")
        try:
            assert database.file_ingest_locks_col.write_concern.acknowledged
        finally:
            await database.close()

    async def test_only_the_owner_can_release(self):
        database, collection = claim_database()
        owner = await database.acquire_file_ingest_claim("uid-1")
        assert owner is not None

        assert await database.release_file_ingest_claim("uid-1", "someone-else") is False
        assert "uid-1" in collection.docs
        assert await database.release_file_ingest_claim("uid-1", owner) is True
        assert "uid-1" not in collection.docs

    async def test_active_check_can_exclude_the_caller(self):
        database, _collection = claim_database()
        owner = await database.acquire_file_ingest_claim("uid-1")

        assert await database.is_file_ingest_claim_active("uid-1") is True
        assert await database.is_file_ingest_claim_active("uid-1", exclude_owner=owner) is False


class TestClaimLifecycle:
    async def test_guard_releases_with_the_owner_token(self, monkeypatch):
        released = []

        async def fake_release(uid, owner):
            released.append((uid, owner))
            return True

        monkeypatch.setattr(canonical_files.db, "release_file_ingest_claim", fake_release)

        async with canonical_files._claim_guard("uid-1", "owner-a"):
            pass

        assert released == [("uid-1", "owner-a")]
        assert not [
            task for task in asyncio.all_tasks()
            if task.get_name().startswith("ingest_claim_renewal")
        ]

    async def test_guard_releases_when_the_body_raises(self, monkeypatch):
        released = []

        async def fake_release(uid, owner):
            released.append((uid, owner))
            return True

        monkeypatch.setattr(canonical_files.db, "release_file_ingest_claim", fake_release)

        with pytest.raises(RuntimeError):
            async with canonical_files._claim_guard("uid-1", "owner-a"):
                raise RuntimeError("boom")

        assert released == [("uid-1", "owner-a")]

    async def test_guard_releases_when_the_body_is_cancelled(self, monkeypatch):
        released = []

        async def fake_release(uid, owner):
            released.append((uid, owner))
            return True

        monkeypatch.setattr(canonical_files.db, "release_file_ingest_claim", fake_release)

        with pytest.raises(asyncio.CancelledError):
            async with canonical_files._claim_guard("uid-1", "owner-a"):
                raise asyncio.CancelledError

        assert released == [("uid-1", "owner-a")]

    async def test_a_cancel_during_release_still_joins_the_renewer(self, monkeypatch):
        release_started = asyncio.Event()
        renewer_finished = asyncio.Event()

        async def slow_release(_uid, _owner):
            release_started.set()
            await asyncio.Event().wait()

        async def renewer(_uid, _owner, stop):
            await stop.wait()
            renewer_finished.set()

        monkeypatch.setattr(canonical_files.db, "release_file_ingest_claim", slow_release)
        monkeypatch.setattr(canonical_files, "_renew_claim_loop", renewer)

        async def body():
            async with canonical_files._claim_guard("uid-1", "owner-a"):
                pass

        task = asyncio.create_task(body())
        await release_started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert renewer_finished.is_set()

    async def test_guard_does_not_cancel_an_in_flight_renewal(self, monkeypatch):
        started = asyncio.Event()
        release = asyncio.Event()
        finished = asyncio.Event()
        cancelled = []

        async def slow_renewer(_uid, _owner, _stop):
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancelled.append(True)
                raise
            finished.set()

        async def fake_release(_uid, _owner):
            return True

        monkeypatch.setattr(canonical_files, "_renew_claim_loop", slow_renewer)
        monkeypatch.setattr(canonical_files.db, "release_file_ingest_claim", fake_release)
        monkeypatch.setattr(canonical_files, "_CLAIM_RENEWER_JOIN_SECONDS", 0.01)

        try:
            async with canonical_files._claim_guard("uid-1", "owner-a"):
                await started.wait()

            assert not finished.is_set()
            assert cancelled == []
        finally:
            release.set()
            await asyncio.wait_for(finished.wait(), timeout=1)

    async def test_a_failed_renewal_retries_on_the_next_tick(self, monkeypatch):
        attempts = []
        retried = asyncio.Event()

        async def flaky(_uid, _owner, ttl_seconds=None):
            attempts.append(ttl_seconds)
            if len(attempts) == 1:
                raise RuntimeError("database gone")
            retried.set()
            return True

        monkeypatch.setattr(canonical_files.db, "renew_file_ingest_claim", flaky)
        stop = asyncio.Event()
        task = asyncio.create_task(
            canonical_files._renew_claim_loop("uid-1", "owner-a", stop, interval=0.01))

        await asyncio.wait_for(retried.wait(), timeout=1)
        stop.set()
        await asyncio.wait_for(task, timeout=1)

    async def test_renewal_calls_renew_until_stopped(self, monkeypatch):
        calls = []
        renewed = asyncio.Event()

        async def fake_renew(_uid, _owner, ttl_seconds=None):
            calls.append(ttl_seconds)
            renewed.set()
            return True

        monkeypatch.setattr(canonical_files.db, "renew_file_ingest_claim", fake_renew)
        stop = asyncio.Event()
        task = asyncio.create_task(
            canonical_files._renew_claim_loop("uid-1", "owner-a", stop, interval=0.01))

        await asyncio.wait_for(renewed.wait(), timeout=1)
        stop.set()
        await asyncio.wait_for(task, timeout=1)
        assert calls[0] == canonical_files._INGEST_CLAIM_TTL_SECONDS

    async def test_the_pre_write_check_detects_a_takeover(self, monkeypatch):
        async def fake_renew(_uid, owner, ttl_seconds=None):
            return owner == "owner-a"

        monkeypatch.setattr(canonical_files.db, "renew_file_ingest_claim", fake_renew)

        assert await canonical_files._claim_still_owned("uid-1", "owner-a") is True
        assert await canonical_files._claim_still_owned("uid-1", "owner-b") is False

    async def test_a_stale_owner_never_writes_the_canonical_record(self, monkeypatch):
        created = []
        released = []

        async def acquire(_uid, ttl_seconds=None):
            return "owner-a"

        async def renew(_uid, _owner, ttl_seconds=None):
            return False  # another worker took the claim over

        async def release(uid, owner):
            released.append((uid, owner))
            return False

        async def no_reusable(_uid):
            return None, None, False

        async def create(record):
            created.append(record)

        async def copy(_message):
            return SimpleNamespace(id=88)

        async def no_winner(_uid, **_kwargs):
            return None

        monkeypatch.setattr(canonical_files, "get_uniqid", lambda _message: "uid-1")
        monkeypatch.setattr(canonical_files, "_get_reusable_canonical_record", no_reusable)
        monkeypatch.setattr(canonical_files, "_wait_for_other_worker_canonical_record", no_winner)
        monkeypatch.setattr(canonical_files, "build_file_record", lambda *a, **k: {"public_hash": "h"})
        monkeypatch.setattr(canonical_files, "_remember", lambda _record: None)
        monkeypatch.setattr(canonical_files.db, "acquire_file_ingest_claim", acquire)
        monkeypatch.setattr(canonical_files.db, "renew_file_ingest_claim", renew)
        monkeypatch.setattr(canonical_files.db, "release_file_ingest_claim", release)
        monkeypatch.setattr(canonical_files.db, "create_file_record", create)

        source = SimpleNamespace(id=9, chat=SimpleNamespace(id=5))
        record, stored, reused = await canonical_files.get_or_create_canonical_file(
            cast(Any, source), cast(Any, copy))

        assert (record, reused) == (None, False)
        assert stored is not None
        assert created == []
        assert released == [("uid-1", "owner-a")]

    async def test_a_stale_owner_reuses_the_winners_record(self, monkeypatch):
        winner = {"public_hash": "w", "file_unique_id": "uid-1"}
        touched = []

        async def acquire(_uid, ttl_seconds=None):
            return "owner-a"

        async def renew(_uid, _owner, ttl_seconds=None):
            return False

        async def release(_uid, _owner):
            return False

        async def no_reusable(_uid):
            return None, None, False

        async def winner_record(_uid, **_kwargs):
            return winner

        async def copy(_message):
            return SimpleNamespace(id=88)

        monkeypatch.setattr(canonical_files, "get_uniqid", lambda _message: "uid-1")
        monkeypatch.setattr(canonical_files, "_get_reusable_canonical_record", no_reusable)
        monkeypatch.setattr(canonical_files, "_wait_for_other_worker_canonical_record", winner_record)
        monkeypatch.setattr(canonical_files, "build_file_record", lambda *a, **k: {"public_hash": "h"})
        monkeypatch.setattr(canonical_files, "schedule_touch_file_record",
                            lambda record, reused=False: touched.append((record, reused)))
        monkeypatch.setattr(canonical_files.db, "acquire_file_ingest_claim", acquire)
        monkeypatch.setattr(canonical_files.db, "renew_file_ingest_claim", renew)
        monkeypatch.setattr(canonical_files.db, "release_file_ingest_claim", release)

        source = SimpleNamespace(id=9, chat=SimpleNamespace(id=5))
        record, stored, reused = await canonical_files.get_or_create_canonical_file(
            cast(Any, source), cast(Any, copy))

        assert record is winner
        assert stored is not None
        assert reused is True
        assert touched == [(winner, True)]

    async def test_a_checkpoint_error_does_not_wait_for_a_winner(self, monkeypatch):
        waited = []

        async def acquire(_uid, ttl_seconds=None):
            return "owner-a"

        async def renew(_uid, _owner, ttl_seconds=None):
            raise RuntimeError("database gone")

        async def release(_uid, _owner):
            return False

        async def no_reusable(_uid):
            return None, None, False

        async def winner_record(_uid, **_kwargs):
            waited.append(_uid)
            return None

        async def copy(_message):
            return SimpleNamespace(id=88)

        monkeypatch.setattr(canonical_files, "get_uniqid", lambda _message: "uid-1")
        monkeypatch.setattr(canonical_files, "_get_reusable_canonical_record", no_reusable)
        monkeypatch.setattr(canonical_files, "_wait_for_other_worker_canonical_record", winner_record)
        monkeypatch.setattr(canonical_files, "build_file_record", lambda *a, **k: {"public_hash": "h"})
        monkeypatch.setattr(canonical_files.db, "acquire_file_ingest_claim", acquire)
        monkeypatch.setattr(canonical_files.db, "renew_file_ingest_claim", renew)
        monkeypatch.setattr(canonical_files.db, "release_file_ingest_claim", release)

        source = SimpleNamespace(id=9, chat=SimpleNamespace(id=5))
        record, stored, reused = await canonical_files.get_or_create_canonical_file(
            cast(Any, source), cast(Any, copy))

        assert (record, reused) == (None, False)
        assert stored is not None
        assert waited == []

    async def test_wait_loop_retries_a_miss_before_giving_up(self, monkeypatch):
        reads = []

        async def flaky(_uid):
            reads.append(None)
            if len(reads) == 1:
                return None, None, False
            return {"public_hash": "h"}, None, False

        async def inactive(_uid, *, exclude_owner=None):
            return False

        monkeypatch.setattr(canonical_files, "_get_reusable_canonical_record", flaky)
        monkeypatch.setattr(canonical_files.db, "is_file_ingest_claim_active", inactive)
        monkeypatch.setattr(canonical_files, "_INGEST_CLAIM_POLL_SECONDS", 0)

        result = await canonical_files._wait_for_other_worker_canonical_record("uid-1")

        assert result == {"public_hash": "h"}
        assert len(reads) == 2

    async def test_wait_loop_stops_after_bounded_misses(self, monkeypatch):
        reads = []

        async def never(_uid):
            reads.append(1)
            return None, None, False

        async def inactive(_uid, *, exclude_owner=None):
            return False

        monkeypatch.setattr(canonical_files, "_get_reusable_canonical_record", never)
        monkeypatch.setattr(canonical_files.db, "is_file_ingest_claim_active", inactive)
        monkeypatch.setattr(canonical_files, "_INGEST_CLAIM_POLL_SECONDS", 0)

        result = await canonical_files._wait_for_other_worker_canonical_record("uid-1")

        assert result is None
        assert len(reads) == canonical_files._INGEST_CLAIM_MISS_POLLS

    async def test_wait_loop_ignores_the_callers_own_claim(self, monkeypatch):
        seen = []

        async def no_record(_uid):
            return None, None, False

        async def active(_uid, *, exclude_owner=None):
            seen.append(exclude_owner)
            return False

        monkeypatch.setattr(canonical_files, "_get_reusable_canonical_record", no_record)
        monkeypatch.setattr(canonical_files.db, "is_file_ingest_claim_active", active)

        result = await canonical_files._wait_for_other_worker_canonical_record(
            "uid-1", exclude_owner="owner-a")

        assert result is None
        assert seen == ["owner-a"] * canonical_files._INGEST_CLAIM_MISS_POLLS

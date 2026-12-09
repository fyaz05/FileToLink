"""Ingest-claim ownership: owner tokens, renewal, and stale-worker fencing."""
import asyncio
import datetime
from types import SimpleNamespace
from typing import Any, cast

from pymongo.errors import DuplicateKeyError

from Thunder.utils import canonical_files
from Thunder.utils.database import Database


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
        if document is None:
            return None
        expires_at = document.get("expires_at")
        if expires_at is not None and expires_at > datetime.datetime.now(datetime.UTC):
            return None
        document.update(update["$set"])
        return dict(document)

    async def update_one(self, filter_, update):
        document = self.docs.get(filter_["_id"])
        if document is None or document.get("owner") != filter_.get("owner"):
            return SimpleNamespace(matched_count=0)
        document.update(update["$set"])
        return SimpleNamespace(matched_count=1)

    async def delete_one(self, filter_):
        document = self.docs.get(filter_["_id"])
        if document is not None and document.get("owner") == filter_.get("owner"):
            del self.docs[filter_["_id"]]
            return SimpleNamespace(deleted_count=1)
        return SimpleNamespace(deleted_count=0)

    async def find_one(self, query, projection=None):
        document = self.docs.get(query["_id"])
        if document is None:
            return None
        expiry = query.get("expires_at", {}).get("$gt")
        if expiry is not None and not document.get("expires_at") > expiry:
            return None
        excluded = query.get("owner", {}).get("$ne")
        if excluded is not None and document.get("owner") == excluded:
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

    async def test_only_the_owner_can_renew(self):
        database, collection = claim_database()
        owner = await database.acquire_file_ingest_claim("uid-1")
        assert owner is not None
        before = collection.docs["uid-1"]["expires_at"]

        assert await database.renew_file_ingest_claim("uid-1", "someone-else") is False
        assert await database.renew_file_ingest_claim("uid-1", owner) is True
        assert collection.docs["uid-1"]["expires_at"] > before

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

        async with canonical_files._claim_guard("uid-1", "owner-a") as lost:
            assert not lost.is_set()

        assert released == [("uid-1", "owner-a")]
        assert not [
            task for task in asyncio.all_tasks()
            if task.get_name().startswith("ingest_claim_renewal")
        ]

    async def test_guard_does_not_cancel_an_in_flight_renewal(self, monkeypatch):
        started = asyncio.Event()
        release = asyncio.Event()
        finished = asyncio.Event()
        cancelled = []

        async def slow_renewer(_uid, _owner, _lost, _stop):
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

    async def test_renewal_failure_flags_the_claim_as_lost(self, monkeypatch):
        async def boom(_uid, _owner, ttl_seconds=None):
            raise RuntimeError("database gone")

        monkeypatch.setattr(canonical_files.db, "renew_file_ingest_claim", boom)
        lost = asyncio.Event()
        stop = asyncio.Event()

        await asyncio.wait_for(
            canonical_files._renew_claim_loop("uid-1", "owner-a", lost, stop, interval=0.01),
            timeout=1,
        )

        assert lost.is_set()

    async def test_renewal_keeps_a_slow_claim_alive(self, monkeypatch):
        renewed = asyncio.Event()

        async def fake_renew(_uid, _owner, ttl_seconds=None):
            renewed.set()
            return True

        monkeypatch.setattr(canonical_files.db, "renew_file_ingest_claim", fake_renew)
        lost = asyncio.Event()
        stop = asyncio.Event()
        task = asyncio.create_task(
            canonical_files._renew_claim_loop("uid-1", "owner-a", lost, stop, interval=0.01))

        await asyncio.wait_for(renewed.wait(), timeout=1)
        stop.set()
        await asyncio.wait_for(task, timeout=1)
        assert not lost.is_set()

    async def test_the_pre_write_check_detects_a_takeover(self, monkeypatch):
        async def fake_renew(_uid, owner, ttl_seconds=None):
            return owner == "owner-a"

        monkeypatch.setattr(canonical_files.db, "renew_file_ingest_claim", fake_renew)
        lost = asyncio.Event()

        assert await canonical_files._claim_still_owned("uid-1", "owner-a", lost) is True
        assert await canonical_files._claim_still_owned("uid-1", "owner-b", lost) is False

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

        monkeypatch.setattr(canonical_files, "get_uniqid", lambda _message: "uid-1")
        monkeypatch.setattr(canonical_files, "_get_reusable_canonical_record", no_reusable)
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
        assert seen == ["owner-a"]

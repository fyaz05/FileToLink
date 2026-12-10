"""CSOT budgets: the client safety net, per-call overrides, and no deadline leaks."""
import asyncio
from typing import cast

import pytest
from pymongo import _csot
from pymongo.asynchronous.collection import AsyncCollection
from pymongo.errors import DuplicateKeyError, ExecutionTimeout

from Thunder.utils import database, preflight, tokens
from Thunder.utils.timeouts import (
    DB_BULK_TIMEOUT_SECONDS,
    DB_OPERATION_TIMEOUT_SECONDS,
    DB_SAMPLE_TIMEOUT_SECONDS,
    db_timeout,
)


def test_database_client_carries_the_default_csot_timeout(monkeypatch):
    captured = {}

    class FakeDatabaseHandle:
        def __getattr__(self, name):
            return object()

    class FakeClient:
        def __init__(self, uri, *args, **kwargs):
            captured.update(kwargs)

        def __getitem__(self, name):
            return FakeDatabaseHandle()

    monkeypatch.setattr(database, "AsyncMongoClient", FakeClient)
    database.Database("mongodb://localhost:27017", "test")
    assert captured["timeoutMS"] == int(DB_OPERATION_TIMEOUT_SECONDS * 1000)

    captured.clear()
    database.Database("mongodb://localhost:27017", "test", timeoutMS=1234)
    assert captured["timeoutMS"] == 1234


async def test_sample_lookup_runs_under_its_own_budget():
    """The sample's 5 s wait_for must outlast the driver bound, not lose to it."""
    seen = []

    class Files:
        async def find_one(self, *args, **kwargs):
            seen.append(_csot.get_timeout())
            return {"canonical_message_id": 7}

    class FakeDB:
        files_col = Files()

    assert await preflight.sample_message_id(FakeDB()) == 7
    assert seen == [DB_SAMPLE_TIMEOUT_SECONDS]


async def test_bulk_token_listing_uses_the_bulk_budget(monkeypatch):
    seen = []

    class Cursor:
        async def to_list(self, length=None):
            seen.append(_csot.get_timeout())
            return []

    class Collection:
        def find(self, *args, **kwargs):
            return Cursor()

    monkeypatch.setattr(tokens.db, "authorized_users_col", Collection())
    assert await tokens.list_allowed() == []
    assert seen == [DB_BULK_TIMEOUT_SECONDS]


def test_nested_db_timeouts_only_shorten():
    with db_timeout(8):
        outer = _csot.remaining()
        assert outer is not None
        with db_timeout(30):
            # TIMEOUT reflects the inner value, but the effective deadline is the min.
            inner = _csot.remaining()
            assert inner is not None
            assert inner <= outer


async def test_a_task_created_inside_a_timeout_inherits_its_deadline():
    """Why contexts wrap single awaits: child tasks copy the absolute deadline."""
    seen = {}

    async def child():
        seen["timeout"] = _csot.get_timeout()

    with db_timeout(4):
        task = asyncio.create_task(child())
    await task
    assert seen["timeout"] == 4


async def test_a_timed_out_operation_leaves_the_next_one_with_a_fresh_budget():
    calls = []

    async def operation(name):
        calls.append((name, _csot.get_timeout()))
        if name == "slow":
            raise ExecutionTimeout("operation timed out", 50)
        return "ok"

    with db_timeout(1):
        with pytest.raises(ExecutionTimeout):
            await operation("slow")
    with db_timeout(1):
        assert await operation("fast") == "ok"
    assert [name for name, _timeout in calls] == ["slow", "fast"]


async def test_writability_probe_shares_one_csot_budget():
    from typing import cast

    from pymongo.asynchronous.database import AsyncDatabase

    seen = []

    class Collection:
        def with_options(self, **_kwargs):
            return self

        async def replace_one(self, *_args, **_kwargs):
            seen.append(_csot.remaining())

        async def drop(self):
            seen.append(_csot.remaining())

    class FakeDB:
        def __getitem__(self, name):
            return Collection()

    instance = database.Database.__new__(database.Database)
    instance.db = cast(AsyncDatabase, FakeDB())
    await instance.verify_writable()

    assert len(seen) == 2
    assert all(value is not None for value in seen), "both commands share one context"
    assert seen[1] <= seen[0]


async def test_an_ambiguous_claim_insert_is_reconciled_by_its_owner_token():
    """A committed claim that times out must not block the file for the TTL."""
    stored = {}

    class Locks:
        occupied = False

        async def insert_one(self, doc):
            if self.occupied:
                raise DuplicateKeyError("claim exists")
            stored.update(doc)
            raise ExecutionTimeout("write timed out", 50)

        async def find_one_and_update(self, *args, **kwargs):
            return None

        async def find_one(self, query):
            return dict(stored)

        async def delete_one(self, query):
            if stored.get("owner_token") == query.get("owner_token"):
                stored.clear()
            return None

    locks = Locks()
    instance = database.Database.__new__(database.Database)
    instance.file_ingest_locks_col = cast(AsyncCollection, locks)

    acquired, token = await instance.acquire_file_ingest_claim("uid-1")
    assert acquired is True
    assert token == stored["owner_token"]

    locks.occupied = True
    stored["owner_token"] = "someone-else"
    acquired, other_token = await instance.acquire_file_ingest_claim("uid-2")
    assert acquired is False
    assert other_token is None

    assert await instance.release_file_ingest_claim("uid-1", "wrong-token") is True
    assert stored, "a foreign token must not release the lease"
    stored["owner_token"] = token
    assert await instance.release_file_ingest_claim("uid-1", token) is True
    assert stored == {}


def test_pymongo_has_the_csot_support_requirements_ask_for():
    import pymongo

    major, minor, patch = (int(part) for part in pymongo.version_tuple[:3])
    assert (major, minor, patch) >= (4, 20, 1)
    assert callable(pymongo.timeout)

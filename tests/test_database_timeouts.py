"""CSOT budgets: the client safety net, per-call overrides, and no deadline leaks."""
import asyncio
from typing import cast

import pytest
from pymongo import ReadPreference, _csot
from pymongo.asynchronous.collection import AsyncCollection
from pymongo.errors import DuplicateKeyError, ExecutionTimeout

from Thunder.utils import database, preflight, tokens
from Thunder.utils.timeouts import (
    DB_BULK_TIMEOUT_SECONDS,
    DB_OPERATION_TIMEOUT_SECONDS,
    DB_SAMPLE_TIMEOUT_SECONDS,
    DB_SAMPLE_WAIT_SECONDS,
    db_timeout,
)


def install_fake_client(monkeypatch):
    captured = {}

    class FakeCollection:
        def with_options(self, **_kwargs):
            return self

    class FakeDatabaseHandle:
        def __getattr__(self, name):
            return FakeCollection()

        def __getitem__(self, name):
            return FakeCollection()

    class FakeClient:
        def __init__(self, uri, *args, **kwargs):
            captured.update(kwargs)

        def __getitem__(self, name):
            return FakeDatabaseHandle()

    monkeypatch.setattr(database, "AsyncMongoClient", FakeClient)
    return captured


def test_database_client_sets_default_csot_timeout(monkeypatch):
    captured = install_fake_client(monkeypatch)
    database.Database("mongodb://localhost:27017", "test")
    assert captured["timeoutMS"] == int(DB_OPERATION_TIMEOUT_SECONDS * 1000)

    captured.clear()
    database.Database("mongodb://localhost:27017", "test", timeoutMS=1234)
    assert captured["timeoutMS"] == 1234


async def test_database_client_keeps_uri_timeout(monkeypatch):
    captured = install_fake_client(monkeypatch)
    database.Database("mongodb://localhost:27017/test?timeoutMS=1000", "test")
    assert "timeoutMS" not in captured


def test_database_keeps_majority_and_primary_claims():
    db = database.Database(
        "mongodb://localhost:27017/test?w=majority&readPreference=secondaryPreferred",
        "test",
    )
    assert db.file_ingest_locks_col.write_concern.document["w"] == "majority"
    assert db.file_ingest_locks_col.read_preference == ReadPreference.PRIMARY
    assert db.col.write_concern.document["w"] == "majority"


def test_database_upgrades_w0_concern_to_w1():
    db = database.Database("mongodb://localhost:27017/test?w=0&wtimeoutMS=500", "test")
    assert db.file_ingest_locks_col.write_concern.acknowledged
    assert db.file_ingest_locks_col.write_concern.document["w"] == 1
    assert db.file_ingest_locks_col.write_concern.document["wtimeout"] == 500
    assert db.col.write_concern.acknowledged


async def test_sample_lookup_runs_under_its_own_budget():
    """The sample's wait_for must outlast the driver bound, not lose to it."""
    seen = []
    queries = []

    class Files:
        async def find_one(self, *args, **kwargs):
            seen.append(_csot.get_timeout())
            queries.append((args, kwargs))
            return {"canonical_message_id": 7}

    class FakeDB:
        files_col = Files()

    assert await preflight.sample_message_id(FakeDB()) == 7
    assert seen == [DB_SAMPLE_TIMEOUT_SECONDS]
    assert queries == [(({},), {
        "sort": [("created_at", -1)],
        "projection": {"canonical_message_id": 1},
    })]
    assert DB_SAMPLE_TIMEOUT_SECONDS < DB_SAMPLE_WAIT_SECONDS


async def test_slow_sample_lookup_falls_back_to_none_within_its_wait_budget(monkeypatch):
    monkeypatch.setattr(preflight, "DB_SAMPLE_WAIT_SECONDS", 0.05)

    class Files:
        async def find_one(self, *args, **kwargs):
            await asyncio.Event().wait()

    class FakeDB:
        files_col = Files()

    assert await preflight.sample_message_id(FakeDB()) is None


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
    seen = []

    class Collection:
        def with_options(self, **_kwargs):
            return self

        async def insert_one(self, *_args, **_kwargs):
            seen.append(_csot.remaining())

        async def delete_one(self, *_args, **_kwargs):
            seen.append(_csot.remaining())

    instance = database.Database.__new__(database.Database)
    instance.preflight_col = cast(AsyncCollection, Collection())
    await instance.verify_writable()

    assert len(seen) == 2
    assert all(value is not None for value in seen), "both commands share one context"
    assert seen[1] <= seen[0]


async def test_ingest_claim_renewal_is_owner_and_expiry_guarded():
    from types import SimpleNamespace

    now = database.datetime.datetime.now(database.datetime.UTC)
    stored = {
        "_id": "uid-1",
        "owner_token": "owner",
        "expires_at": now + database.datetime.timedelta(seconds=10),
    }

    class Locks:
        async def update_one(self, query, update):
            expiry_filter = query["expires_at"]["$gt"]
            matches = (
                stored.get("_id") == query.get("_id")
                and stored.get("owner_token") == query.get("owner_token")
                and stored.get("expires_at") > expiry_filter
            )
            if matches:
                stored.update(update["$max"])
            return SimpleNamespace(matched_count=int(matches))

    instance = database.Database.__new__(database.Database)
    instance.file_ingest_locks_col = cast(AsyncCollection, Locks())
    original_expiry = stored["expires_at"]

    assert await instance.renew_file_ingest_claim("uid-1", "owner", ttl_seconds=60)
    assert stored["expires_at"] > original_expiry
    assert not await instance.renew_file_ingest_claim("uid-1", "other", ttl_seconds=60)

    stored["expires_at"] = database.datetime.datetime.now(database.datetime.UTC)
    assert not await instance.renew_file_ingest_claim("uid-1", "owner", ttl_seconds=60)


@pytest.mark.parametrize("acknowledged", [False, True])
async def test_claim_insert_uses_the_write_acknowledgement(acknowledged):
    from types import SimpleNamespace

    class Locks:
        async def insert_one(self, _document):
            return SimpleNamespace(acknowledged=acknowledged)

    instance = database.Database.__new__(database.Database)
    instance.file_ingest_locks_col = cast(AsyncCollection, Locks())

    acquired, owner_token = await instance.acquire_file_ingest_claim("uid-1")

    assert acquired is acknowledged
    assert (owner_token is not None) is acknowledged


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
            from types import SimpleNamespace

            if stored.get("owner_token") == query.get("owner_token"):
                stored.clear()
                return SimpleNamespace(deleted_count=1)
            return SimpleNamespace(deleted_count=0)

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

    assert await instance.release_file_ingest_claim("uid-1", "wrong-token") is False
    assert stored, "a foreign token must not release the lease"
    stored["owner_token"] = token
    assert await instance.release_file_ingest_claim("uid-1", token) is True
    assert stored == {}


async def test_renewal_round_trips_bson_millisecond_precision():
    """A committed then timed-out renewal must not be marked lost due to BSON precision."""

    from bson import BSON, codec_options

    now = database.datetime.datetime.now(database.datetime.UTC)
    stored = {"expires_at": now + database.datetime.timedelta(seconds=120)}

    class Locks:
        async def update_one(self, *_args, **_kwargs):
            raise ExecutionTimeout("update timed out", 50)

        async def find_one(self, query, projection=None):
            encoded = BSON.encode({"value": stored["expires_at"]})
            return {"expires_at": BSON(encoded).decode(
                codec_options=codec_options.CodecOptions(tz_aware=True))["value"]}

    instance = database.Database.__new__(database.Database)
    instance.file_ingest_locks_col = cast(AsyncCollection, Locks())

    assert await instance.renew_file_ingest_claim("uid-1", "owner", ttl_seconds=60)


async def test_claim_recovery_read_uses_the_primary(monkeypatch):
    from pymongo import ReadPreference

    options = {}

    class Collection:
        def with_options(self, **kwargs):
            options.update(kwargs)
            return self

        async def find_one(self, *_args, **_kwargs):
            return None

    instance = database.Database.__new__(database.Database)
    instance.files_col = cast(AsyncCollection, Collection())
    assert await instance.get_file_by_unique_id("uid-1", primary=True) is None
    assert options == {"read_preference": ReadPreference.PRIMARY}


def test_pymongo_has_the_csot_support_requirements_ask_for():
    import pymongo

    major, minor, patch = (int(part) for part in pymongo.version_tuple[:3])
    assert (major, minor, patch) >= (4, 20, 1)
    assert callable(pymongo.timeout)


def test_uri_has_timeout_ms_detects_semicolon_and_query_params():
    assert database._uri_has_timeout_ms("mongodb://localhost:27017/db?timeoutMS=5000") is True
    assert database._uri_has_timeout_ms("mongodb://localhost:27017/db?retryWrites=true;timeoutMS=5000") is True
    assert database._uri_has_timeout_ms("mongodb://localhost:27017/db?retryWrites=true") is False


async def test_acquire_claim_reconcile_rejects_expired_claim():
    expired = database.datetime.datetime.now(database.datetime.UTC) - database.datetime.timedelta(seconds=5)

    class Locks:
        async def insert_one(self, doc):
            self.stored = {**doc, "expires_at": expired}
            raise ExecutionTimeout("write timed out", 50)

        async def find_one(self, _query):
            return dict(self.stored)

    instance = database.Database.__new__(database.Database)
    instance.file_ingest_locks_col = cast(AsyncCollection, Locks())

    acquired, owner_token = await instance.acquire_file_ingest_claim("uid-expired")
    assert acquired is False
    assert owner_token is None


async def test_is_user_authorized_strict_propagates_db_errors():
    class FailingAuth:
        async def find_one(self, _query, _projection=None):
            raise RuntimeError("mongo unavailable")

    instance = database.Database.__new__(database.Database)
    instance.authorized_users_col = cast(AsyncCollection, FailingAuth())

    with pytest.raises(RuntimeError, match="mongo unavailable"):
        await instance.is_user_authorized_strict(42)


@pytest.mark.parametrize("via_duplicate", [False, True])
async def test_acquire_claim_reconcile_runs_under_fresh_csot_budget(via_duplicate):
    seen = {}

    class Locks:
        async def insert_one(self, _doc):
            if via_duplicate:
                raise DuplicateKeyError("claim exists")
            await asyncio.sleep(0.05)
            seen["after_write"] = _csot.remaining()
            raise ExecutionTimeout("write timed out", 50)

        async def find_one_and_update(self, *_args, **_kwargs):
            await asyncio.sleep(0.05)
            seen["after_write"] = _csot.remaining()
            raise ExecutionTimeout("update timed out", 50)

        async def find_one(self, _query):
            seen["reconcile"] = _csot.remaining()
            return None

    instance = database.Database.__new__(database.Database)
    instance.file_ingest_locks_col = cast(AsyncCollection, Locks())

    assert await instance.acquire_file_ingest_claim("uid-reconcile") == (False, None)
    assert seen["after_write"] is not None
    assert seen["reconcile"] is not None
    assert seen["reconcile"] > 0
    assert seen["reconcile"] > seen["after_write"]


async def test_renew_claim_reconcile_runs_under_fresh_csot_budget():
    seen = {}

    class Locks:
        async def update_one(self, *_args, **_kwargs):
            await asyncio.sleep(0.05)
            seen["after_write"] = _csot.remaining()
            raise ExecutionTimeout("update timed out", 50)

        async def find_one(self, _query, projection=None):
            seen["reconcile"] = _csot.remaining()
            return None

    instance = database.Database.__new__(database.Database)
    instance.file_ingest_locks_col = cast(AsyncCollection, Locks())

    assert await instance.renew_file_ingest_claim("uid-reconcile", "owner", ttl_seconds=60) is False
    assert seen["after_write"] is not None
    assert seen["reconcile"] is not None
    assert seen["reconcile"] > 0
    assert seen["reconcile"] > seen["after_write"]

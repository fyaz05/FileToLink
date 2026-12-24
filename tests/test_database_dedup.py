"""Verify _deduplicate_users awaits AsyncCollection.aggregate coroutine on DuplicateKeyError."""
import asyncio
from types import SimpleNamespace
from typing import cast

import pytest
from pymongo.asynchronous.collection import AsyncCollection
from pymongo.errors import DuplicateKeyError, ExecutionTimeout, OperationFailure

from Thunder.utils.database import PREFLIGHT_MARKER_TTL_SECONDS, Database
from Thunder.utils.ttl_cache import TTLCache


class FakeCursor:
    """Mirrors AsyncCommandCursor: async-iterable once awaited."""

    def __init__(self, docs):
        self._docs = docs

    def __aiter__(self):
        async def gen():
            for doc in self._docs:
                yield doc
        return gen()


class FakeDeleteResult:
    def __init__(self, deleted_count):
        self.deleted_count = deleted_count


class FakeCollection:
    """Mirrors the pymongo async shapes this path uses."""

    def __init__(self, keep_ids=None):
        self._keep_ids = keep_ids or []
        self.deleted_filter = None
        self.indexes = []

    async def aggregate(self, pipeline):
        return FakeCursor([{"_id": doc_id} for doc_id in self._keep_ids])

    async def delete_many(self, filter_):
        self.deleted_filter = filter_
        return FakeDeleteResult(len(self._keep_ids))

    async def create_index(self, *args, **kwargs):
        self.indexes.append((args, kwargs))
        return "index_name"


class RecoveryCollection(FakeCollection):
    """Fails the unique-id index once, like a collection holding duplicates."""

    def __init__(self, keep_ids):
        super().__init__(keep_ids)
        self.failed_once = False

    async def create_index(self, *args, **kwargs):
        if not self.failed_once and args == ("id",) and kwargs.get("unique"):
            self.failed_once = True
            raise DuplicateKeyError("duplicate key error")
        return "index_name"


def make_db(users_col, preflight_col=None):
    """A Database with no client: only the collection attributes are used."""
    db = Database.__new__(Database)
    db._known_users = TTLCache(60, 4)
    db._known_users_generation = 0
    db.col = users_col
    for name in ("banned_users_col", "banned_channels_col", "token_col",
                 "authorized_users_col", "restart_message_col", "files_col",
                 "file_ingest_locks_col"):
        setattr(db, name, FakeCollection())
    db.preflight_col = cast(AsyncCollection, preflight_col or FakeCollection())
    return db


async def test_deduplicate_users_awaits_the_aggregate_cursor():
    col = FakeCollection(keep_ids=[10, 20])
    db = make_db(col)

    db._known_users.set(30, True)

    await db._deduplicate_users()

    assert col.deleted_filter == {"_id": {"$nin": [10, 20]}}
    assert 30 not in db._known_users, "a user removed by the cleanup must be able to register again"


async def test_an_interrupted_cleanup_still_forgets_known_users():
    """Regression: a user removed before the error stayed cached and was not registered again."""
    class InterruptedCollection(FakeCollection):
        async def delete_many(self, filter_):
            raise ExecutionTimeout("interrupted", code=50)

    db = make_db(InterruptedCollection(keep_ids=[10]))
    db._known_users.set(30, True)

    with pytest.raises(ExecutionTimeout):
        await db._deduplicate_users()

    assert 30 not in db._known_users
    assert db._known_users_generation == 1


async def test_ensure_indexes_recovers_from_duplicate_keys():
    """Verify ensure_indexes recovers from DuplicateKeyError by running deduplication."""
    col = RecoveryCollection(keep_ids=[10, 20])
    db = make_db(col)

    assert await db.ensure_indexes() is True
    assert col.deleted_filter == {"_id": {"$nin": [10, 20]}}


async def test_ensure_indexes_expires_preflight_markers():
    preflight = FakeCollection()
    db = make_db(FakeCollection(), preflight_col=preflight)

    assert await db.ensure_indexes() is True
    assert preflight.indexes == [
        (("created_at",), {"expireAfterSeconds": PREFLIGHT_MARKER_TTL_SECONDS})
    ]


class FailingIndexCollection(FakeCollection):
    def __init__(self, failing_key):
        super().__init__()
        self.failing_key = failing_key

    async def create_index(self, *args, **kwargs):
        self.indexes.append((args, kwargs))
        if args and args[0] == self.failing_key:
            raise OperationFailure("index failed", code=1)
        return "index_name"


async def test_ensure_indexes_attempts_every_index_after_a_failure():
    failing = FailingIndexCollection("user_id")
    db = make_db(FakeCollection())
    db.banned_users_col = failing

    assert await db.ensure_indexes(raise_on_error=False) is False
    assert failing.indexes, "the failing index was attempted"
    assert db.files_col.indexes, "later indexes must still be attempted"
    assert db.preflight_col.indexes, "the last index must still be attempted"


async def test_ensure_indexes_reports_first_failure_before_remaining_builds_finish():
    release = asyncio.Event()
    later_started = asyncio.Event()
    notified = asyncio.Event()

    class BlockingFilesCollection(FakeCollection):
        async def create_index(self, *args, **kwargs):
            self.indexes.append((args, kwargs))
            if args and args[0] == "public_hash":
                later_started.set()
                await release.wait()
            return "index_name"

    db = make_db(FakeCollection())
    db.files_col = BlockingFilesCollection()
    db.banned_users_col = FailingIndexCollection("user_id")

    task = asyncio.create_task(
        db.ensure_indexes(raise_on_error=False, on_failure=notified.set)
    )
    await asyncio.wait_for(later_started.wait(), timeout=1)
    assert notified.is_set(), "the first failure must be published before later builds finish"
    assert not task.done()
    release.set()
    assert await task is False
    assert db.files_col.indexes
    assert db.preflight_col.indexes


async def test_ensure_indexes_raises_first_failure_after_attempting_the_rest():
    failing = FailingIndexCollection("user_id")
    db = make_db(FakeCollection())
    db.banned_users_col = failing

    with pytest.raises(OperationFailure):
        await db.ensure_indexes()
    assert db.files_col.indexes
    assert db.preflight_col.indexes


class LeakyFailureCollection(FakeCollection):
    async def create_index(self, *args, **kwargs):
        raise OperationFailure("mongodb://user:secret@host/db failed", code=85)


async def test_index_failure_log_keeps_diagnostic_fields_without_credentials(monkeypatch):
    from Thunder.utils import database

    logged = []
    monkeypatch.setattr(
        database.logger, "error", lambda text, *args, **kwargs: logged.append(text)
    )
    db = make_db(FakeCollection())
    db.banned_users_col = LeakyFailureCollection()

    assert await db.ensure_indexes(raise_on_error=False) is False
    log_text = "\n".join(logged)
    assert "OperationFailure (code 85)" in log_text, log_text
    assert "mongodb://" not in log_text, log_text
    assert "secret" not in log_text, log_text


class FailingDedupeCollection(FakeCollection):
    async def create_index(self, *args, **kwargs):
        self.indexes.append((args, kwargs))
        if args == ("id",):
            raise DuplicateKeyError("duplicate key error")
        return "index_name"

    async def aggregate(self, pipeline):
        raise OperationFailure("dedupe failed", code=1)


async def test_users_dedupe_failure_does_not_skip_later_indexes():
    db = make_db(FailingDedupeCollection())

    assert await db.ensure_indexes(raise_on_error=False) is False
    assert db.files_col.indexes
    assert db.preflight_col.indexes


class RecordingCollection(FakeCollection):
    def __init__(self):
        super().__init__()
        self.query = None
        self.upsert = None
        self.options: dict = {}
        self.matched = True

    def with_options(self, **kwargs):
        self.options = kwargs
        return self

    async def replace_one(self, query, record, upsert=False):
        self.query = query
        self.upsert = upsert
        return SimpleNamespace(matched_count=1 if self.matched else 0)


async def test_replace_file_record_conditions_on_the_expected_message():
    col = RecordingCollection()
    db = make_db(col)
    db.files_col = col

    replaced = await db.replace_file_record(
        {"file_unique_id": "uid-1", "canonical_message_id": 88},
        expected_canonical_message_id=77,
    )
    assert replaced is True
    assert col.query == {"file_unique_id": "uid-1", "canonical_message_id": 77}
    assert col.upsert is False, "a conditional replacement must never insert"
    assert col.options["write_concern"].acknowledged, "matched_count needs an acknowledged write"

    replaced = await db.replace_file_record({"file_unique_id": "uid-1", "canonical_message_id": 88})
    assert replaced is True
    assert col.query == {"file_unique_id": "uid-1"}
    assert col.upsert is True

    # None is a real predicate (a missing field), not "unconditional".
    replaced = await db.replace_file_record(
        {"file_unique_id": "uid-1", "canonical_message_id": 88},
        expected_canonical_message_id=None,
    )
    assert replaced is True
    assert col.query == {"file_unique_id": "uid-1", "canonical_message_id": None}
    assert col.upsert is False


async def test_an_unmatched_replacement_returns_false():
    col = RecordingCollection()
    col.matched = False
    db = make_db(col)
    db.files_col = col

    assert await db.replace_file_record(
        {"file_unique_id": "uid-1", "canonical_message_id": 88},
        expected_canonical_message_id=77,
    ) is False


async def test_token_queries_by_user_have_a_matching_index(monkeypatch):
    from Thunder.utils import tokens
    from Thunder.vars import Var

    db = make_db(FakeCollection())
    assert await db.ensure_indexes() is True
    compound = [args[0] for args, _ in db.token_col.indexes if isinstance(args[0], list)]
    assert compound == [[("user_id", 1), ("activated", 1), ("expires_at", -1)]]
    index_fields = [field for field, _ in compound[0]]

    queries = []

    async def find_one(query, *args, **kwargs):
        queries.append(query)
        return None

    async def not_authorized(_user_id):
        return False

    monkeypatch.setattr(Var, "TOKEN_ENABLED", True, raising=False)
    monkeypatch.setattr(tokens.db.token_col, "find_one", find_one)
    monkeypatch.setattr(tokens, "allowed", not_authorized)
    await tokens.check(4242)
    monkeypatch.setattr(tokens.db, "save_main_token", lambda **kwargs: asyncio.sleep(0))
    await tokens.generate(4242)
    assert len(queries) == 2
    for query in queries:
        fields = list(query)
        # Equality/range fields form a prefix of the index, so no query scans other users.
        assert fields[0] == "user_id"
        assert set(fields) <= set(index_fields)
        assert index_fields[:len(fields)] == sorted(fields, key=index_fields.index)

"""MongoDB access, indexes, and duplicate-user recovery."""

import asyncio
import datetime
import secrets
import time
from collections import OrderedDict
from collections.abc import Callable
from functools import partial
from typing import Any
from urllib.parse import parse_qs, urlsplit

from pymongo import AsyncMongoClient, ReadPreference, WriteConcern
from pymongo.asynchronous.collection import AsyncCollection
from pymongo.errors import ConfigurationError, DuplicateKeyError, InvalidURI, PyMongoError

from Thunder.utils.config_values import ConfigError
from Thunder.utils.logger import logger
from Thunder.utils.timeouts import (
    DB_INDEX_TIMEOUT_SECONDS,
    DB_OPERATION_TIMEOUT_SECONDS,
    db_timeout,
)
from Thunder.vars import Var

PREFLIGHT_COLLECTION = "_preflight"
PREFLIGHT_MARKER_TTL_SECONDS = 3600
# Ban lookups run on every request. Ban/unban here invalidates at once; other
# processes see a change within the TTL.
BAN_CACHE_TTL_SECONDS = 60
BAN_CACHE_MAX_ITEMS = 4096

_UNCONDITIONAL = object()


def _index_failure_reason(exc: Exception) -> str:
    reason = type(exc).__name__
    code = getattr(exc, "code", None)
    if code is not None:
        reason += f" (code {code})"
    if getattr(exc, "timeout", False):
        reason += " [timeout]"
    return reason


def _acknowledged_write(collection: AsyncCollection, *, primary: bool = False) -> AsyncCollection:
    """Require acknowledged writes (and primary reads if set) without weakening w='majority'."""
    options: dict[str, Any] = {}
    write_concern = getattr(collection, "write_concern", None)
    if write_concern is None or not write_concern.acknowledged:
        document = getattr(write_concern, "document", {}) or {}
        options["write_concern"] = WriteConcern(
            w=1,
            wtimeout=document.get("wtimeout"),
            j=document.get("j"),
            fsync=document.get("fsync"),
        )
    if primary and getattr(collection, "read_preference", None) != ReadPreference.PRIMARY:
        options["read_preference"] = ReadPreference.PRIMARY
    return collection.with_options(**options) if options else collection


def _uri_has_timeout_ms(uri: str) -> bool:
    try:
        from pymongo.uri_parser_shared import _validate_uri

        options = _validate_uri(uri, validate=False, warn=False, normalize=False)["options"]
    except Exception:
        options = parse_qs(urlsplit(uri).query)
    return any(key.lower() == "timeoutms" for key in options)


class Database:
    def __init__(self, uri: str, database_name: str, *args, **kwargs):
        # CSOT bounds each operation end to end, but an explicit URI timeout
        # must win over our default.
        if not _uri_has_timeout_ms(uri):
            kwargs.setdefault("timeoutMS", int(DB_OPERATION_TIMEOUT_SECONDS * 1000))
        # CSOT bounds network waits, so the legacy options below are connection
        # settings only: while CSOT is active it supersedes them.
        kwargs.setdefault("serverSelectionTimeoutMS", 10000)
        kwargs.setdefault("connectTimeoutMS", 20000)
        try:
            self._client = AsyncMongoClient(uri, *args, **kwargs)
        except (ConfigurationError, InvalidURI, ValueError) as exc:
            # Include constructor URI errors in the startup report.
            raise ConfigError([
                f"DATABASE_URL is malformed ({type(exc).__name__}); "
                "use a mongodb:// or mongodb+srv:// connection string"
            ]) from None
        self.db = self._client[database_name]
        # Config rejects w=0; keep acknowledged writes for direct construction too.
        self.col: AsyncCollection = _acknowledged_write(self.db.users)
        self.banned_users_col: AsyncCollection = _acknowledged_write(self.db.banned_users)
        self.banned_channels_col: AsyncCollection = _acknowledged_write(self.db.banned_channels)
        self.token_col: AsyncCollection = _acknowledged_write(self.db.tokens)
        self.authorized_users_col: AsyncCollection = _acknowledged_write(self.db.authorized_users)
        self.restart_message_col: AsyncCollection = _acknowledged_write(self.db.restart_message)
        self.files_col: AsyncCollection = _acknowledged_write(self.db.files)
        # Claims need acknowledged writes and primary reads for timeout reconciliation.
        self.file_ingest_locks_col: AsyncCollection = _acknowledged_write(
            self.db.file_ingest_locks, primary=True
        )
        self.preflight_col: AsyncCollection = _acknowledged_write(
            self.db[PREFLIGHT_COLLECTION]
        )
        self._ban_cache: OrderedDict[int, tuple[float, dict[str, Any] | None]] = OrderedDict()
        self._ban_generation = 0

    def invalidate_ban_cache(self, user_id: int | None = None) -> None:
        self._ban_generation += 1
        if user_id is None:
            self._ban_cache.clear()
        else:
            self._ban_cache.pop(user_id, None)

    async def _deduplicate_users(self) -> None:
        pipeline = [
            {"$sort": {"join_date": 1}},
            {"$group": {"_id": "$id", "doc_id": {"$first": "$_id"}}},
            {"$project": {"_id": "$doc_id"}}
        ]
        keep_ids = [doc["_id"] async for doc in await self.col.aggregate(pipeline)]
        if keep_ids:
            result = await self.col.delete_many({"_id": {"$nin": keep_ids}})
            if result.deleted_count > 0:
                logger.warning(f"Deduplicated {result.deleted_count} duplicate user documents.")

    async def ensure_indexes(
        self,
        *,
        raise_on_error: bool = True,
        on_failure: Callable[[], None] | None = None,
    ) -> bool:
        deadline = time.monotonic() + DB_INDEX_TIMEOUT_SECONDS
        failures: list[Exception] = []

        async def attempt(label: str, operation) -> None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"index budget exhausted before {label}")
            with db_timeout(remaining):
                await operation()

        async def create_user_id_index() -> None:
            try:
                await self.col.create_index("id", unique=True)
            except DuplicateKeyError:
                logger.warning("Duplicate users found, deduplicating...")
                await self._deduplicate_users()
                await self.col.create_index("id", unique=True)

        index_specs = (
            ("banned_users.user_id",
             partial(self.banned_users_col.create_index, "user_id", unique=True)),
            ("banned_channels.channel_id",
             partial(self.banned_channels_col.create_index, "channel_id", unique=True)),
            ("tokens.token",
             partial(self.token_col.create_index, "token", unique=True)),
            ("authorized_users.user_id",
             partial(self.authorized_users_col.create_index, "user_id", unique=True)),
            ("users.id", create_user_id_index),
            ("tokens.expires_at",
             partial(self.token_col.create_index, "expires_at", expireAfterSeconds=0)),
            ("tokens.activated",
             partial(self.token_col.create_index, "activated")),
            # check(), generate() and get_user() look tokens up by user.
            ("tokens.user_id_activated_expires_at",
             partial(self.token_col.create_index,
                     [("user_id", 1), ("activated", 1), ("expires_at", 1)])),
            ("restart_message.message_id",
             partial(self.restart_message_col.create_index, "message_id", unique=True)),
            ("restart_message.timestamp",
             partial(self.restart_message_col.create_index, "timestamp", expireAfterSeconds=3600)),
            ("files.file_unique_id",
             partial(self.files_col.create_index, "file_unique_id", unique=True)),
            ("files.public_hash",
             partial(self.files_col.create_index, "public_hash", unique=True)),
            ("files.canonical_message_id",
             partial(self.files_col.create_index, "canonical_message_id", unique=True)),
            ("files.created_at",
             partial(self.files_col.create_index, "created_at")),
            ("files.last_seen_at",
             partial(self.files_col.create_index, "last_seen_at")),
            ("file_ingest_locks.expires_at",
             partial(self.file_ingest_locks_col.create_index, "expires_at", expireAfterSeconds=0)),
            ("preflight.created_at",
             partial(self.preflight_col.create_index,
                     "created_at", expireAfterSeconds=PREFLIGHT_MARKER_TTL_SECONDS)),
        )
        for label, operation in index_specs:
            try:
                await attempt(label, operation)
            except Exception as e:
                logger.error(f"Error ensuring index {label}: {_index_failure_reason(e)}")
                failures.append(e)
                if len(failures) == 1 and on_failure is not None:
                    on_failure()

        if failures:
            if raise_on_error:
                raise failures[0]
            return False
        logger.debug("Database indexes ensured.")
        return True

    async def ping(self) -> dict:
        return await self._client.admin.command("ping")

    async def verify_writable(self) -> None:
        """Write to a throwaway collection; read-only logins fail here."""
        collection = _acknowledged_write(self.preflight_col)
        # Unique per probe so concurrent probes never delete each other's marker.
        # One budget for both commands: two independent 8 s bounds would
        # outlast preflight's 12 s guard.
        with db_timeout():
            marker_id = f"preflight:{secrets.token_hex(16)}"
            try:
                await collection.insert_one({
                    "_id": marker_id,
                    "created_at": datetime.datetime.now(datetime.UTC),
                })
            finally:
                try:
                    await collection.delete_one({"_id": marker_id})
                except Exception as e:
                    # Best-effort; leftover markers expire via the TTL index.
                    logger.debug(
                        f"Could not delete {PREFLIGHT_COLLECTION} marker: {type(e).__name__}"
                    )

    def new_user(self, user_id: int) -> dict:
        try:
            return {
                'id': user_id,
                'join_date': datetime.datetime.now(datetime.UTC)
            }
        except Exception as e:
            logger.error(f"Error in new_user for user {user_id}: {e}", exc_info=True)
            raise

    async def add_user(self, user_id: int) -> bool:
        try:
            result = await self.col.update_one(
                {'id': user_id},
                {'$setOnInsert': self.new_user(user_id)},
                upsert=True
            )
            if result.upserted_id:
                logger.debug(f"Added new user {user_id} to database.")
                return True
            return False
        except Exception as e:
            logger.error(f"Error in add_user for user {user_id}: {e}", exc_info=True)
            raise


    async def is_user_exist(self, user_id: int) -> bool:
        """Read-only existence check. For user registration, use add_user() instead."""
        try:
            user = await self.col.find_one({'id': user_id}, {'_id': 1})
            return bool(user)
        except Exception as e:
            logger.error(f"Error in is_user_exist for user {user_id}: {e}", exc_info=True)
            raise

    async def total_users_count(self) -> int:
        try:
            return await self.col.count_documents({})
        except Exception as e:
            logger.error(f"Error in total_users_count: {e}", exc_info=True)
            return 0

    async def get_authorized_users_count(self) -> int:
        try:
            return await self.authorized_users_col.count_documents({})
        except Exception as e:
            logger.error(f"Error in get_authorized_users_count: {e}", exc_info=True)
            return 0

    async def get_authorized_user_ids(self) -> list[Any]:
        return await self.authorized_users_col.distinct("user_id")

    async def get_regular_users_count(self, *, auth_ids: list[Any] | None = None) -> int:
        try:
            excluded = await self.get_authorized_user_ids() if auth_ids is None else auth_ids
            return await self.col.count_documents({"id": {"$nin": excluded}})
        except Exception as e:
            logger.error(f"Error in get_regular_users_count: {e}", exc_info=True)
            return 0

    async def get_all_users(self):
        try:
            return self.col.find({})
        except Exception as e:
            logger.error(f"Error in get_all_users: {e}", exc_info=True)
            return self.col.find({"_id": {"$exists": False}})

    async def get_authorized_users_cursor(self):
        try:
            return self.authorized_users_col.find({})
        except Exception as e:
            logger.error(f"Error in get_authorized_users_cursor: {e}", exc_info=True)
            return self.authorized_users_col.find({"_id": {"$exists": False}})

    async def get_regular_users_cursor(self, *, auth_ids: list[Any] | None = None):
        try:
            excluded = await self.get_authorized_user_ids() if auth_ids is None else auth_ids
            return self.col.find({"id": {"$nin": excluded}})
        except Exception as e:
            logger.error(f"Error in get_regular_users_cursor: {e}", exc_info=True)
            return self.col.find({"_id": {"$exists": False}})

    async def delete_user(self, user_id: int):
        try:
            await self.col.delete_one({'id': user_id})
            logger.debug(f"Deleted user {user_id}.")
        except Exception as e:
            logger.error(f"Error in delete_user for user {user_id}: {e}", exc_info=True)
            raise


    async def add_banned_user(
        self, user_id: int, banned_by: int | None = None,
        reason: str | None = None
    ):
        try:
            ban_data = {
                "user_id": user_id,
                "banned_at": datetime.datetime.now(datetime.UTC),
                "banned_by": banned_by,
                "reason": reason
            }
            try:
                await self.banned_users_col.update_one(
                    {"user_id": user_id},
                    {"$set": ban_data},
                    upsert=True
                )
            finally:
                self.invalidate_ban_cache(user_id)
            logger.debug(f"Added/Updated banned user {user_id}. Reason: {reason}")
        except Exception as e:
            logger.error(f"Error in add_banned_user for user {user_id}: {e}", exc_info=True)
            raise

    async def remove_banned_user(self, user_id: int) -> bool:
        try:
            try:
                result = await self.banned_users_col.delete_one({"user_id": user_id})
            finally:
                self.invalidate_ban_cache(user_id)
            if result.deleted_count > 0:
                logger.debug(f"Removed banned user {user_id}.")
                return True
            return False
        except Exception as e:
            logger.error(f"Error in remove_banned_user for user {user_id}: {e}", exc_info=True)
            return False

    async def is_user_banned(self, user_id: int) -> dict[str, Any] | None:
        # Errors propagate and are not cached: a failed lookup must never read as "not banned".
        now = time.monotonic()
        cached = self._ban_cache.get(user_id)
        if cached is not None and now < cached[0]:
            self._ban_cache.move_to_end(user_id)
            return cached[1]
        generation = self._ban_generation
        record = await self.banned_users_col.find_one({"user_id": user_id})
        if generation == self._ban_generation:
            self._ban_cache[user_id] = (now + BAN_CACHE_TTL_SECONDS, record)
            self._ban_cache.move_to_end(user_id)
            while len(self._ban_cache) > BAN_CACHE_MAX_ITEMS:
                self._ban_cache.popitem(last=False)
        return record

    async def add_banned_channel(
        self, channel_id: int, banned_by: int | None = None,
        reason: str | None = None
    ):
        try:
            ban_data = {
                "channel_id": channel_id,
                "banned_at": datetime.datetime.now(datetime.UTC),
                "banned_by": banned_by,
                "reason": reason
            }
            await self.banned_channels_col.update_one(
                {"channel_id": channel_id},
                {"$set": ban_data},
                upsert=True
            )
            logger.debug(f"Added/Updated banned channel {channel_id}. Reason: {reason}")
        except Exception as e:
            logger.error(f"Error in add_banned_channel for channel {channel_id}: {e}", exc_info=True)
            raise

    async def remove_banned_channel(self, channel_id: int) -> bool:
        try:
            result = await self.banned_channels_col.delete_one({"channel_id": channel_id})
            if result.deleted_count > 0:
                logger.debug(f"Removed banned channel {channel_id}.")
                return True
            return False
        except Exception as e:
            logger.error(f"Error in remove_banned_channel for channel {channel_id}: {e}", exc_info=True)
            return False

    async def is_channel_banned(self, channel_id: int) -> dict[str, Any] | None:
        # Errors propagate: a failed lookup must never read as "not banned".
        return await self.banned_channels_col.find_one({"channel_id": channel_id})

    async def save_main_token(
        self,
        user_id: int,
        token_value: str,
        expires_at: datetime.datetime,
        created_at: datetime.datetime,
        activated: bool,
    ) -> None:
        try:
            await self.token_col.update_one(
                {"user_id": user_id, "token": token_value},
                {"$set": {
                    "expires_at": expires_at,
                    "created_at": created_at,
                    "activated": activated
                    }
                },
                upsert=True
            )
            logger.debug(f"Saved main token {token_value} for user {user_id} with activated status {activated}.")
        except Exception as e:
            logger.error(f"Error saving main token for user {user_id}: {e}", exc_info=True)
            raise


    async def add_restart_message(self, message_id: int, chat_id: int) -> None:
        try:
            await self.restart_message_col.insert_one({
                "message_id": message_id,
                "chat_id": chat_id,
                "timestamp": datetime.datetime.now(datetime.UTC)
            })
            logger.debug(f"Added restart message {message_id} for chat {chat_id}.")
        except Exception as e:
            logger.error(f"Error adding restart message {message_id}: {e}", exc_info=True)

    async def get_restart_message(self) -> dict[str, Any] | None:
        try:
            return await self.restart_message_col.find_one(sort=[("timestamp", -1)])
        except Exception as e:
            logger.error(f"Error getting restart message: {e}", exc_info=True)
            return None

    async def delete_restart_message(self, message_id: int) -> None:
        try:
            await self.restart_message_col.delete_one({"message_id": message_id})
            logger.debug(f"Deleted restart message {message_id}.")
        except Exception as e:
            logger.error(f"Error deleting restart message {message_id}: {e}", exc_info=True)

    async def is_user_authorized_strict(self, user_id: int) -> bool:
        """Authorization lookup that propagates DB errors instead of returning False."""
        user = await self.authorized_users_col.find_one({'user_id': user_id}, {'_id': 1})
        return bool(user)

    async def is_user_authorized(self, user_id: int) -> bool:
        try:
            return await self.is_user_authorized_strict(user_id)
        except Exception as e:
            logger.error(f"Error in is_user_authorized for user {user_id}: {_index_failure_reason(e)}")
            return False

    async def get_file_by_unique_id(
        self, file_unique_id: str, *, primary: bool = False
    ) -> dict[str, Any] | None:
        # Errors propagate: a lookup failure must not read as "no record",
        # which would trigger a duplicate upload.
        collection = (
            self.files_col.with_options(read_preference=ReadPreference.PRIMARY)
            if primary else self.files_col
        )
        return await collection.find_one({"file_unique_id": file_unique_id})

    async def get_file_by_hash(self, public_hash: str) -> dict[str, Any] | None:
        return await self.files_col.find_one({"public_hash": public_hash})

    async def get_file_by_message_id(self, canonical_message_id: int) -> dict[str, Any] | None:
        try:
            return await self.files_col.find_one({"canonical_message_id": canonical_message_id})
        except Exception as e:
            logger.error(
                f"Error getting file by message_id {canonical_message_id}: {e}",
                exc_info=True
            )
            return None

    async def create_file_record(self, file_record: dict[str, Any]) -> None:
        try:
            await self.files_col.insert_one(file_record)
        except Exception as e:
            logger.error(
                f"Error creating canonical file record for {file_record.get('file_unique_id')}: {e}",
                exc_info=True
            )
            raise

    async def replace_file_record(
        self,
        file_record: dict[str, Any],
        *,
        expected_canonical_message_id: int | None | object = _UNCONDITIONAL,
    ) -> bool:
        """Replace a record; optionally only if it still points at the expected message.

        A timed-out replacement can still be applied by the server later. The
        expected id makes that late write a no-op once another worker committed
        a different canonical message. A conditional replacement never upserts:
        before the unique indexes exist, an unmatched upsert would insert a
        second record for the same file. Pass ``None`` to condition on a
        missing canonical_message_id; omit the argument for an unconditional
        upsert.

        Returns False when a conditional replacement no longer matched.
        """
        query: dict[str, Any] = {"file_unique_id": file_record["file_unique_id"]}
        try:
            if expected_canonical_message_id is _UNCONDITIONAL:
                await self.files_col.replace_one(query, file_record, upsert=True)
                return True
            query["canonical_message_id"] = expected_canonical_message_id
            # matched_count needs an acknowledged write concern (fakes bypass __init__).
            collection = _acknowledged_write(self.files_col)
            result = await collection.replace_one(query, file_record, upsert=False)
            return bool(result.matched_count)
        except Exception as e:
            logger.error(
                f"Error replacing canonical file record for {file_record.get('file_unique_id')}: "
                f"{_index_failure_reason(e)}"
            )
            raise

    async def touch_file_record(
        self,
        public_hash: str,
        *,
        reused: bool = False,
        raise_on_error: bool = False
    ) -> bool:
        try:
            update_doc: dict[str, Any] = {
                "$set": {"last_seen_at": datetime.datetime.now(datetime.UTC)},
                "$inc": {"seen_count": 1}
            }
            if reused:
                update_doc["$inc"]["reuse_count"] = 1
            await self.files_col.update_one({"public_hash": public_hash}, update_doc)
            return True
        except Exception as e:
            logger.error(f"Error touching canonical file {public_hash}: {e}", exc_info=True)
            if raise_on_error:
                raise
            return False

    async def acquire_file_ingest_claim(
        self,
        file_unique_id: str,
        *,
        ttl_seconds: int = 60
    ) -> tuple[bool, str | None]:
        """Acquire a lease; return (acquired, owner_token).

        A CSOT timeout can mean the server applied the write just before the
        client gave up. The ownership token lets us reconcile that outcome by
        reading the lease back, so an applied insert is never treated as a
        failure that blocks this file for the whole TTL.
        """
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        owner_token = secrets.token_hex(8)
        now = datetime.datetime.now(datetime.UTC)
        claim_fields = {
            "created_at": now,
            "expires_at": now + datetime.timedelta(seconds=ttl_seconds),
            "owner_token": owner_token,
        }

        async def reconcile() -> tuple[bool, str | None]:
            try:
                with db_timeout():
                    claim = await self.file_ingest_locks_col.find_one({"_id": file_unique_id})
            except Exception as e:
                logger.error(
                    f"Error reconciling ingest claim for {file_unique_id}: {_index_failure_reason(e)}"
                )
                return False, None
            if not claim or claim.get("owner_token") != owner_token:
                return False, None
            expires_at = claim.get("expires_at")
            if not isinstance(expires_at, datetime.datetime):
                return False, None
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=datetime.UTC)
            if expires_at > datetime.datetime.now(datetime.UTC):
                return True, owner_token
            return False, None

        try:
            with db_timeout():
                try:
                    result = await self.file_ingest_locks_col.insert_one({
                        "_id": file_unique_id,
                        **claim_fields
                    })
                    if not result.acknowledged:
                        logger.error("Unacknowledged MongoDB write while acquiring ingest claim")
                        return False, None
                    return True, owner_token
                except DuplicateKeyError:
                    try:
                        result = await self.file_ingest_locks_col.find_one_and_update(
                            {
                                "_id": file_unique_id,
                                "$or": [
                                    {"expires_at": {"$lte": now}},
                                    {"expires_at": {"$exists": False}}
                                ]
                            },
                            {
                                "$set": claim_fields
                            },
                            return_document=False
                        )
                        return (True, owner_token) if result else (False, None)
                    except Exception as e:
                        if not (isinstance(e, PyMongoError) and e.timeout):
                            logger.error(
                                f"Error updating ingest claim for {file_unique_id}: "
                                f"{_index_failure_reason(e)}"
                            )
                        raise
                except Exception as e:
                    if not (isinstance(e, PyMongoError) and e.timeout):
                        logger.error(
                            f"Error acquiring ingest claim for {file_unique_id}: "
                            f"{_index_failure_reason(e)}"
                        )
                    raise
        except PyMongoError as e:
            if e.timeout:
                return await reconcile()
            raise

    async def renew_file_ingest_claim(
        self,
        file_unique_id: str,
        owner_token: str,
        *,
        ttl_seconds: int = 60,
    ) -> bool:
        """Extend an unexpired claim owned by this worker; never resurrect a lost lease."""
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")

        now = datetime.datetime.now(datetime.UTC)
        expires_at = now + datetime.timedelta(seconds=ttl_seconds)
        # BSON stores milliseconds; match that precision when comparing a
        # readback after an ambiguous write.
        expires_at = expires_at.replace(microsecond=(expires_at.microsecond // 1000) * 1000)
        try:
            with db_timeout():
                result = await self.file_ingest_locks_col.update_one(
                    {
                        "_id": file_unique_id,
                        "owner_token": owner_token,
                        "expires_at": {"$gt": now},
                    },
                    {"$max": {"expires_at": expires_at}},
                )
                return bool(result.matched_count)
        except Exception as e:
            if not (isinstance(e, PyMongoError) and e.timeout):
                logger.error(
                    f"Error renewing ingest claim for {file_unique_id}: {_index_failure_reason(e)}"
                )
                return False
        try:
            with db_timeout():
                claim = await self.file_ingest_locks_col.find_one(
                    {"_id": file_unique_id, "owner_token": owner_token},
                    {"expires_at": 1},
                )
        except Exception as reconcile_error:
            logger.error(
                f"Error reconciling ingest claim renewal for {file_unique_id}: "
                f"{_index_failure_reason(reconcile_error)}"
            )
            return False
        current_expiry = claim.get("expires_at") if claim else None
        if not isinstance(current_expiry, datetime.datetime):
            return False
        if current_expiry.tzinfo is None:
            current_expiry = current_expiry.replace(tzinfo=datetime.UTC)
        current_expiry = current_expiry.replace(
            microsecond=(current_expiry.microsecond // 1000) * 1000)
        return (
            current_expiry >= expires_at
            and current_expiry > datetime.datetime.now(datetime.UTC)
        )

    async def release_file_ingest_claim(self, file_unique_id: str, owner_token: str) -> bool:
        """Release our lease; the token prevents deleting another worker's claim."""
        try:
            result = await self.file_ingest_locks_col.delete_one(
                {"_id": file_unique_id, "owner_token": owner_token})
            return bool(result.deleted_count)
        except Exception as e:
            logger.error(
                f"Error releasing ingest claim for {file_unique_id}: {_index_failure_reason(e)}"
            )
            return False

    async def is_file_ingest_claim_active(self, file_unique_id: str) -> bool:
        try:
            claim = await self.file_ingest_locks_col.find_one(
                {
                    "_id": file_unique_id,
                    "expires_at": {"$gt": datetime.datetime.now(datetime.UTC)}
                },
                {"_id": 1}
            )
            return bool(claim)
        except Exception as e:
            logger.error(
                f"Error checking ingest claim for {file_unique_id}: {_index_failure_reason(e)}"
            )
            raise

    async def close(self):
        if not self._client:
            return
        try:
            await self._client.close()
        finally:
            # pymongo can leave its cursor task pending; drain it, bounded.
            current = asyncio.current_task()
            pending = [
                task for task in asyncio.all_tasks()
                if task is not current and not task.done()
                and "pymongo" in task.get_name()
            ]
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.wait(pending, timeout=2)

db = Database(Var.DATABASE_URL, Var.DATABASE_NAME)

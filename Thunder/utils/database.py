"""MongoDB access, indexes, and duplicate-user recovery."""

import asyncio
import datetime
import uuid
from typing import Any

from pymongo import AsyncMongoClient, WriteConcern
from pymongo.asynchronous.collection import AsyncCollection
from pymongo.errors import ConfigurationError, DuplicateKeyError, InvalidURI

from Thunder.utils.config_values import ConfigError
from Thunder.utils.logger import logger
from Thunder.vars import Var

PREFLIGHT_COLLECTION = "_preflight"

class Database:
    def __init__(self, uri: str, database_name: str, *args, **kwargs):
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
        self.col: AsyncCollection = self.db.users
        self.banned_users_col: AsyncCollection = self.db.banned_users
        self.banned_channels_col: AsyncCollection = self.db.banned_channels
        self.token_col: AsyncCollection = self.db.tokens
        self.authorized_users_col: AsyncCollection = self.db.authorized_users
        self.restart_message_col: AsyncCollection = self.db.restart_message
        self.files_col: AsyncCollection = self.db.files
        # Claims need acknowledged writes for matched/deleted counts, even if
        # DATABASE_URL sets an unacknowledged default.
        self.file_ingest_locks_col: AsyncCollection = self.db.file_ingest_locks.with_options(
            write_concern=WriteConcern(w=1)
        )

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

    async def ensure_indexes(self, *, raise_on_error: bool = True) -> bool:
        try:
            await self.banned_users_col.create_index("user_id", unique=True)
            await self.banned_channels_col.create_index("channel_id", unique=True)
            await self.token_col.create_index("token", unique=True)
            await self.authorized_users_col.create_index("user_id", unique=True)
            try:
                await self.col.create_index("id", unique=True)
            except DuplicateKeyError:
                logger.warning("Duplicate users found, deduplicating...")
                await self._deduplicate_users()
                await self.col.create_index("id", unique=True)
            await self.token_col.create_index("expires_at", expireAfterSeconds=0)
            await self.token_col.create_index("activated")
            await self.restart_message_col.create_index("message_id", unique=True)
            await self.restart_message_col.create_index("timestamp", expireAfterSeconds=3600)
            await self.files_col.create_index("file_unique_id", unique=True)
            await self.files_col.create_index("public_hash", unique=True)
            await self.files_col.create_index("canonical_message_id", unique=True)
            await self.files_col.create_index("created_at")
            await self.files_col.create_index("last_seen_at")
            # TTL is cleanup only: claim ownership is enforced by owner tokens.
            await self.file_ingest_locks_col.create_index("expires_at", expireAfterSeconds=0)

            logger.debug("Database indexes ensured.")
            return True
        except Exception as e:
            logger.error(f"Error in ensure_indexes: {e}", exc_info=True)
            if raise_on_error:
                raise
            return False

    async def ping(self) -> dict:
        return await self._client.admin.command("ping")

    async def verify_writable(self) -> None:
        """Write to a throwaway collection; read-only logins fail here."""
        collection = self.db[PREFLIGHT_COLLECTION].with_options(
            write_concern=WriteConcern(w=1)
        )
        # One unique marker per invocation: concurrent probes (another bot
        # instance, /doctor during boot) must never delete each other's write.
        marker_id = f"preflight:{uuid.uuid4().hex}"
        marker_written = False
        try:
            await collection.insert_one({"_id": marker_id})
            marker_written = True
        finally:
            # Only clean up a marker that may exist, and never let cleanup
            # outlive the caller's timeout after a failed write.
            if marker_written:
                try:
                    await collection.delete_one({"_id": marker_id})
                except Exception as e:
                    # A failed delete must not mask the write result or turn
                    # a successful write into a reported failure.
                    logger.debug(
                        f"Could not delete {PREFLIGHT_COLLECTION} marker: {type(e).__name__}")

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
            await self.banned_users_col.update_one(
                {"user_id": user_id},
                {"$set": ban_data},
                upsert=True
            )
            logger.debug(f"Added/Updated banned user {user_id}. Reason: {reason}")
        except Exception as e:
            logger.error(f"Error in add_banned_user for user {user_id}: {e}", exc_info=True)
            raise

    async def remove_banned_user(self, user_id: int) -> bool:
        try:
            result = await self.banned_users_col.delete_one({"user_id": user_id})
            if result.deleted_count > 0:
                logger.debug(f"Removed banned user {user_id}.")
                return True
            return False
        except Exception as e:
            logger.error(f"Error in remove_banned_user for user {user_id}: {e}", exc_info=True)
            return False

    async def is_user_banned(self, user_id: int) -> dict[str, Any] | None:
        try:
            return await self.banned_users_col.find_one({"user_id": user_id})
        except Exception as e:
            logger.error(f"Error in is_user_banned for user {user_id}: {e}", exc_info=True)
            return None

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
        try:
            return await self.banned_channels_col.find_one({"channel_id": channel_id})
        except Exception as e:
            logger.error(f"Error in is_channel_banned for channel {channel_id}: {e}", exc_info=True)
            return None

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

    async def is_user_authorized(self, user_id: int) -> bool:
        try:
            user = await self.authorized_users_col.find_one({'user_id': user_id}, {'_id': 1})
            return bool(user)
        except Exception as e:
            logger.error(f"Error in is_user_authorized for user {user_id}: {e}", exc_info=True)
            return False

    async def get_file_by_unique_id(self, file_unique_id: str) -> dict[str, Any] | None:
        try:
            return await self.files_col.find_one({"file_unique_id": file_unique_id})
        except Exception as e:
            logger.error(f"Error getting file by unique_id {file_unique_id}: {e}", exc_info=True)
            return None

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

    async def replace_file_record(self, file_record: dict[str, Any]) -> None:
        try:
            await self.files_col.replace_one(
                {"file_unique_id": file_record["file_unique_id"]},
                file_record,
                upsert=True
            )
        except Exception as e:
            logger.error(
                f"Error replacing canonical file record for {file_record.get('file_unique_id')}: {e}",
                exc_info=True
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
    ) -> str | None:
        """Claim ingest for a file; returns the owner token, or None if held."""
        now = datetime.datetime.now(datetime.UTC)
        owner = uuid.uuid4().hex
        claim_fields = {
            "owner": owner,
            "created_at": now,
            "expires_at": now + datetime.timedelta(seconds=ttl_seconds)
        }
        try:
            await self.file_ingest_locks_col.insert_one({
                "_id": file_unique_id,
                **claim_fields
            })
            return owner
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
                return owner if result else None
            except Exception as e:
                logger.error(f"Error updating ingest claim for {file_unique_id}: {type(e).__name__}")
                raise
        except Exception as e:
            logger.error(f"Error acquiring ingest claim for {file_unique_id}: {type(e).__name__}")
            raise

    async def renew_file_ingest_claim(
        self,
        file_unique_id: str,
        owner: str,
        *,
        ttl_seconds: int = 60
    ) -> bool:
        """Extend a held claim; False means another owner holds it now.

        Raises on driver errors (the caller decides whether that means loss).
        """
        expires_at = datetime.datetime.now(datetime.UTC) + datetime.timedelta(seconds=ttl_seconds)
        try:
            result = await self.file_ingest_locks_col.update_one(
                {"_id": file_unique_id, "owner": owner},
                # $max: a concurrent renewal must never shorten the lease.
                {"$max": {"expires_at": expires_at}}
            )
            return result.matched_count == 1
        except Exception as e:
            logger.error(f"Error renewing ingest claim for {file_unique_id}: {type(e).__name__}")
            raise

    async def release_file_ingest_claim(self, file_unique_id: str, owner: str) -> bool:
        """Delete a claim only if this owner still holds it.

        Returns False when another owner holds it or the driver errors.
        """
        try:
            result = await self.file_ingest_locks_col.delete_one(
                {"_id": file_unique_id, "owner": owner}
            )
            if result.deleted_count == 0:
                logger.debug(f"Ingest claim for {file_unique_id} was no longer owned.")
            return result.deleted_count > 0
        except Exception as e:
            logger.error(f"Error releasing ingest claim for {file_unique_id}: {type(e).__name__}")
            return False

    async def is_file_ingest_claim_active(
        self,
        file_unique_id: str,
        *,
        exclude_owner: str | None = None
    ) -> bool:
        query: dict[str, Any] = {
            "_id": file_unique_id,
            "expires_at": {"$gt": datetime.datetime.now(datetime.UTC)}
        }
        if exclude_owner is not None:
            query["owner"] = {"$ne": exclude_owner}
        try:
            claim = await self.file_ingest_locks_col.find_one(query, {"_id": 1})
            return bool(claim)
        except Exception as e:
            logger.error(f"Error checking ingest claim for {file_unique_id}: {type(e).__name__}")
            raise

    async def close(self):
        if not self._client:
            return
        await self._client.close()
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

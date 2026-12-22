"""Token gate: who may generate links while TOKEN_ENABLED is on.

Issues, validates and expires access tokens, and tracks the separate list of
permanently authorized users.
"""

import asyncio
import random
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any

import pyrogram.errors

from Thunder.utils.database import db
from Thunder.utils.logger import logger
from Thunder.utils.timeouts import DB_BULK_TIMEOUT_SECONDS, db_timeout
from Thunder.vars import Var


def _utcnow() -> datetime:
    """Naive UTC timestamp, matching the values already stored in MongoDB."""
    return datetime.now(UTC).replace(tzinfo=None)

async def check(user_id: int) -> bool:
    try:
        logger.debug(f"Token validation started for user: {user_id}")
        if not getattr(Var, "TOKEN_ENABLED", False):
            logger.debug("Token system disabled - access granted")
            return True
        if user_id == Var.OWNER_ID:
            logger.debug("Owner access granted")
            return True
        current_time = _utcnow()
        if await allowed(user_id):
            return True
        token_result = await db.token_col.find_one(
            {"user_id": user_id, "expires_at": {"$gt": current_time}, "activated": True},
            {"_id": 1}
        )
        access_granted = bool(token_result)
        logger.debug(f"Token validation {'SUCCESS' if access_granted else 'FAILURE'} for user: {user_id}")
        return access_granted
    except Exception as e:
        logger.error(f"Error in check for user {user_id}: {e}", exc_info=True)
        raise

async def generate(user_id: int) -> str:
    try:
        logger.debug(f"Token generation started for user: {user_id}")
        existing_token_doc = await db.token_col.find_one(
            {"user_id": user_id, "activated": False, "expires_at": {"$gt": _utcnow()}},
            {"token": 1}
        )
        if existing_token_doc:
            logger.debug(f"Returning existing unactivated token for user: {user_id}")
            return existing_token_doc["token"]
        token_str = secrets.token_urlsafe(32)
        masked_token = f"{token_str[:4]}...{token_str[-4:]}"
        logger.debug(f"Generated new token: {masked_token}")
        max_retries = 3
        base_delay = 0.5
        for attempt in range(max_retries):
            try:
                ttl_hours = getattr(Var, "TOKEN_TTL_HOURS", 24)
                created_at = _utcnow()
                expires_at = created_at + timedelta(hours=ttl_hours)
                await db.save_main_token(
                    user_id=user_id,
                    token_value=token_str,
                    expires_at=expires_at,
                    created_at=created_at,
                    activated=False
                )
                logger.debug(f"New token generated and saved successfully for user: {user_id}")
                return token_str
            except pyrogram.errors.RPCError as e:
                logger.error(f"Telegram API error while generating new token for user {user_id}: {e}", exc_info=True)
                raise
            except Exception as e:
                if attempt < max_retries - 1:
                    delay = base_delay * (2 ** attempt) + random.uniform(0, 0.1)
                    logger.warning(
                        f"Database error (attempt {attempt + 1}/{max_retries}) "
                        f"while saving new token: {e}. Retrying in {delay:.2f} seconds.",
                        exc_info=True,
                    )
                    await asyncio.sleep(delay)
                else:
                    logger.error(
                        f"Failed to generate and save new token for user {user_id} after {max_retries} attempts: {e}",
                        exc_info=True,
                    )
                    raise
        return ""
    except Exception as e:
        logger.error(f"Error in generate for user {user_id}: {e}", exc_info=True)
        raise

async def allowed(user_id: int) -> bool:
    """Shares the rate limiter's cache, which authorize/deauthorize invalidate."""
    try:
        from Thunder.utils.rate_limiter import rate_limiter

        return await rate_limiter.lookup_authorized(user_id)
    except Exception as e:
        logger.error(f"Error in allowed for user {user_id}: {e}", exc_info=True)
        raise

async def authorize(user_id: int, authorized_by: int) -> bool:
    try:
        auth_data = {
            "user_id": user_id,
            "authorized_by": authorized_by,
            "authorized_at": _utcnow()
        }
        from Thunder.utils.rate_limiter import rate_limiter

        try:
            await db.authorized_users_col.update_one(
                {"user_id": user_id},
                {"$set": auth_data},
                upsert=True
            )
        finally:
            # A timed-out write may still have been applied.
            rate_limiter.invalidate_auth_cache(user_id)
        return True
    except Exception as e:
        logger.error(f"Error in authorize for user {user_id}: {e}", exc_info=True)
        raise

async def deauthorize(user_id: int) -> bool:
    try:
        from Thunder.utils.rate_limiter import rate_limiter

        try:
            result = await db.authorized_users_col.delete_one({"user_id": user_id})
        finally:
            rate_limiter.invalidate_auth_cache(user_id)
        return result.deleted_count > 0
    except Exception as e:
        logger.error(f"Error in deauthorize for user {user_id}: {e}", exc_info=True)
        raise

async def get_user(user_id: int) -> dict[str, Any] | None:
    try:
        return await db.token_col.find_one({"user_id": user_id})
    except Exception as e:
        logger.error(f"Error in get_user for user {user_id}: {e}", exc_info=True)
        return None

async def list_allowed() -> list[dict[str, Any]]:
    try:
        cursor = db.authorized_users_col.find(
            {},
            {"user_id": 1, "authorized_by": 1, "authorized_at": 1}
        )
        with db_timeout(DB_BULK_TIMEOUT_SECONDS):
            return await cursor.to_list(length=None)
    except Exception as e:
        logger.error(f"Error in list_allowed: {e}", exc_info=True)
        return []

async def list_tokens() -> list[dict[str, Any]]:
    try:
        current_time = _utcnow()
        cursor = db.token_col.find(
            {"expires_at": {"$gt": current_time}},
            {"user_id": 1, "expires_at": 1, "created_at": 1, "activated": 1}
        )
        with db_timeout(DB_BULK_TIMEOUT_SECONDS):
            return await cursor.to_list(length=None)
    except Exception as e:
        logger.error(f"Error in list_tokens: {e}", exc_info=True)
        return []

async def cleanup_expired_tokens() -> int:
    try:
        current_time = _utcnow()
        logger.debug("Cleaning up expired tokens")
        result = await db.token_col.delete_many({"expires_at": {"$lte": current_time}})
        logger.debug(f"Cleaned up {result.deleted_count} expired tokens")
        return result.deleted_count
    except Exception as e:
        logger.error(f"Error in cleanup_expired_tokens: {e}", exc_info=True)
        return 0

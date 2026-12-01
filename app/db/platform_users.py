"""Access to the global ``platform_users`` collection (plan §6.2, §25).

The collection is exempt from the tenant guard, so every query here names the
platform user explicitly; there is no ambient tenant scope to rely on.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from bson import ObjectId
from bson.errors import InvalidId
from pymongo.errors import DuplicateKeyError

from app.core.errors import DuplicateEntityError
from app.db.client import TenantConnectionRegistry
from app.db.identities import normalize_email
from app.models.platform_user import PlatformUser

PLATFORM_USERS_COLLECTION = "platform_users"
PLATFORM_AUDIT_LOGS_COLLECTION = "platform_audit_logs"


class PlatformUserRepository:
    """Explicit lookups and writes over platform users."""

    def __init__(self, registry: TenantConnectionRegistry) -> None:
        self._collection = registry.database[PLATFORM_USERS_COLLECTION]

    async def get(self, platform_user_id: str) -> PlatformUser | None:
        object_id = _object_id(platform_user_id)
        if object_id is None:
            return None
        document = await self._collection.find_one({"_id": object_id})
        return None if document is None else PlatformUser.model_validate(document)

    async def find_by_email(self, email: str) -> PlatformUser | None:
        """The single query platform login uses, keyed by the normalised email."""
        document = await self._collection.find_one(
            {"email_normalized": normalize_email(email)}
        )
        return None if document is None else PlatformUser.model_validate(document)

    async def create(self, platform_user: PlatformUser) -> PlatformUser:
        document = platform_user.model_dump(by_alias=True, exclude_none=True)
        try:
            result = await self._collection.insert_one(document)
        except DuplicateKeyError as exc:
            raise DuplicateEntityError("a platform user with this email already exists") from exc
        return platform_user.model_copy(update={"id": str(result.inserted_id)})

    async def update(self, platform_user_id: str, changes: dict[str, Any]) -> PlatformUser | None:
        object_id = _object_id(platform_user_id)
        if object_id is None:
            return None
        document = await self._collection.find_one_and_update(
            {"_id": object_id},
            {"$set": {**changes, "updated_at": datetime.now(UTC)}},
            return_document=True,
        )
        return None if document is None else PlatformUser.model_validate(document)

    async def mark_login(self, platform_user_id: str, *, now: datetime | None = None) -> None:
        object_id = _object_id(platform_user_id)
        if object_id is None:
            return
        await self._collection.update_one(
            {"_id": object_id},
            {"$set": {"last_login_at": now or datetime.now(UTC), "updated_at": datetime.now(UTC)}},
        )

    async def record_failed_login(
        self, platform_user_id: str, *, now: datetime | None = None
    ) -> None:
        object_id = _object_id(platform_user_id)
        if object_id is None:
            return
        await self._collection.update_one(
            {"_id": object_id},
            {
                "$inc": {"failed_login_count": 1},
                "$set": {"updated_at": now or datetime.now(UTC)},
            },
        )


async def write_platform_audit(
    registry: TenantConnectionRegistry,
    *,
    actor_id: str | None,
    actor_email: str,
    action: str,
    target_tenant_id: str | None = None,
    target_user_id: str | None = None,
    detail: dict[str, Any] | None = None,
) -> None:
    """Append one platform action to ``platform_audit_logs``.

    Platform audit rows never carry patient data and are outside the tenant guard.
    """
    await registry.database[PLATFORM_AUDIT_LOGS_COLLECTION].insert_one(
        {
            "actor_id": actor_id,
            "actor_email": actor_email,
            "action": action,
            "target_tenant_id": target_tenant_id,
            "target_user_id": target_user_id,
            "detail": detail or {},
            "created_at": datetime.now(UTC),
        }
    )


def _object_id(value: str) -> ObjectId | None:
    try:
        return ObjectId(value)
    except (InvalidId, TypeError):
        return None


__all__ = [
    "PLATFORM_AUDIT_LOGS_COLLECTION",
    "PLATFORM_USERS_COLLECTION",
    "PlatformUserRepository",
    "write_platform_audit",
]

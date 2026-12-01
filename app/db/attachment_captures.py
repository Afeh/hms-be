"""Access to short-lived visit capture links."""

from __future__ import annotations

from datetime import UTC, datetime

from bson import ObjectId
from bson.errors import InvalidId

from app.db.indexes import ATTACHMENT_CAPTURES_COLLECTION
from app.db.repository import TenantRepository
from app.models.attachment_capture import AttachmentCaptureSession


class AttachmentCaptureRepository(TenantRepository[AttachmentCaptureSession]):
    """A tenant's capture-session collection."""

    model = AttachmentCaptureSession

    async def find_by_token_hash(self, token_hash: str) -> AttachmentCaptureSession | None:
        return await self.find_one({"token_hash": token_hash})

    async def record_upload(self, session_id: str) -> None:
        """Count a stored image without touching the optimistic-lock version."""
        try:
            object_id = ObjectId(session_id)
        except (InvalidId, TypeError):
            return
        await self._collection.update_one(
            {"_id": object_id},
            {
                "$inc": {"uploaded_count": 1},
                "$set": {"last_used_at": datetime.now(UTC)},
            },
        )

    async def revoke(self, session_id: str) -> AttachmentCaptureSession | None:
        try:
            object_id = ObjectId(session_id)
        except (InvalidId, TypeError):
            return None
        document = await self._collection.find_one_and_update(
            {"_id": object_id, "revoked_at": None},
            {
                "$set": {
                    "revoked_at": datetime.now(UTC),
                    "updated_at": datetime.now(UTC),
                }
            },
            return_document=True,
        )
        return None if document is None else self.model.model_validate(document)


__all__ = ["ATTACHMENT_CAPTURES_COLLECTION", "AttachmentCaptureRepository"]

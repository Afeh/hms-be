"""A short-lived link that lets a phone add images to one visit."""

from __future__ import annotations

from datetime import datetime

from app.db.tenancy import TenantDocument


class AttachmentCaptureSession(TenantDocument):
    """A bearer token scoped to one visit, created by a signed-in user.

    Only the SHA-256 hash of the token is stored, so a database leak cannot be
    replayed as a working capture link.
    """

    token_hash: str
    visit_id: str
    patient_id: str
    expires_at: datetime
    revoked_at: datetime | None = None
    last_used_at: datetime | None = None
    uploaded_count: int = 0


__all__ = ["AttachmentCaptureSession"]

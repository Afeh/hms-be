"""Private image attachments on visits, stored in Cloudflare R2."""

from __future__ import annotations

import hashlib
import logging
import secrets
from datetime import UTC, datetime, timedelta

from bson import ObjectId
from bson.errors import InvalidId

from app.core.context import get_context
from app.core.errors import ApiError
from app.db.attachment_captures import (
    ATTACHMENT_CAPTURES_COLLECTION,
    AttachmentCaptureRepository,
)
from app.db.client import TenantConnectionRegistry
from app.db.patients import PATIENTS_COLLECTION, PatientRepository
from app.db.visit_attachments import VISIT_ATTACHMENTS_COLLECTION, VisitAttachmentRepository
from app.db.visits import VISITS_COLLECTION, VisitRepository
from app.models.attachment_capture import AttachmentCaptureSession
from app.models.visit import Visit
from app.models.visit_attachment import VisitAttachment
from app.schemas.attachment import AttachmentResponse, DownloadUrlSchema
from app.schemas.attachment_capture import CaptureSessionResponse, CaptureSessionStatusResponse
from app.services.storage import (
    PresignedDownload,
    Storage,
    StorageUnavailableError,
)
from app.utils.pagination import InvalidCursorError

logger = logging.getLogger(__name__)

ALLOWED_IMAGE_TYPES: frozenset[str] = frozenset(
    {"image/jpeg", "image/png", "image/webp", "image/heic"}
)


def _attachment_repository(
    registry: TenantConnectionRegistry,
    tenant_id: str,
) -> VisitAttachmentRepository:
    return VisitAttachmentRepository(registry.collection(tenant_id, VISIT_ATTACHMENTS_COLLECTION))


def _visit_repository(
    registry: TenantConnectionRegistry,
    tenant_id: str,
) -> VisitRepository:
    return VisitRepository(registry.collection(tenant_id, VISITS_COLLECTION))


def _patient_repository(
    registry: TenantConnectionRegistry,
    tenant_id: str,
) -> PatientRepository:
    return PatientRepository(registry.collection(tenant_id, PATIENTS_COLLECTION))


def _capture_repository(
    registry: TenantConnectionRegistry,
    tenant_id: str,
) -> AttachmentCaptureRepository:
    return AttachmentCaptureRepository(
        registry.collection(tenant_id, ATTACHMENT_CAPTURES_COLLECTION)
    )


def _storage_unavailable() -> ApiError:
    return ApiError(503, "dependency_unavailable", "Object storage is unavailable")


def _storage_key(tenant_id: str, visit: Visit, visit_id: str) -> str:
    """A tenant-prefixed key that contains no user-supplied path segments."""
    random_part = secrets.token_urlsafe(24)
    return f"t/{tenant_id}/patients/{visit.patient_id}/visits/{visit_id}/attachments/{random_part}"


def _safe_filename(value: str | None) -> str:
    """Keep only a basename; the storage key never uses it, but metadata does."""
    name = (value or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    if not name or name in {".", ".."} or "\x00" in name:
        raise ApiError(422, "invalid_filename", "An image filename is required")
    if len(name) > 255:
        raise ApiError(422, "invalid_filename", "The image filename is too long")
    return name


def _normalise_content_type(value: str | None) -> str:
    return (value or "").split(";", 1)[0].strip().lower()


async def _require_open_visit(
    registry: TenantConnectionRegistry,
    tenant_id: str,
    visit_id: str,
) -> Visit:
    visit = await _visit_repository(registry, tenant_id).get(visit_id)
    if visit is None:
        raise ApiError(404, "not_found", "Visit not found")
    if visit.status != "open":
        raise ApiError(409, "visit_not_open", "Images can only be added to an open visit")
    return visit


async def _get_attachment(
    repository: VisitAttachmentRepository,
    attachment_id: str,
    visit_id: str,
) -> VisitAttachment:
    attachment = await repository.get(attachment_id)
    if attachment is None or attachment.visit_id != visit_id:
        raise ApiError(404, "not_found", "Attachment not found")
    return attachment


async def _download_instruction(
    storage: Storage,
    attachment: VisitAttachment,
) -> PresignedDownload:
    try:
        return await storage.presign_download(key=attachment.storage_key)
    except StorageUnavailableError as exc:
        raise _storage_unavailable() from exc


async def attachment_response(
    attachment: VisitAttachment,
    storage: Storage,
) -> AttachmentResponse:
    """Return the metadata plus a usable download URL for a stored attachment."""
    if attachment.status != "uploaded":
        return AttachmentResponse.from_model(attachment)

    download = await _download_instruction(storage, attachment)
    return AttachmentResponse.from_model(
        attachment,
        download_url=download.url,
        download_expires_at=download.expires_at,
    )


async def _delete_quietly(storage: Storage, key: str) -> None:
    """Best-effort cleanup when metadata could not be saved after an upload."""
    try:
        await storage.delete_object(key=key)
    except StorageUnavailableError:
        logger.warning("could not delete orphaned visit image", extra={"storage_key": key})


async def upload_attachment(
    registry: TenantConnectionRegistry,
    tenant_id: str,
    visit_id: str,
    *,
    filename: str | None,
    content_type: str | None,
    data: bytes,
    caption: str | None,
    storage: Storage,
    max_image_bytes: int,
    actor_id: str | None = None,
) -> AttachmentResponse:
    """Store one uploaded image and create its metadata in a single request."""
    visit = await _require_open_visit(registry, tenant_id, visit_id)
    safe_filename = _safe_filename(filename)
    normalised_type = _normalise_content_type(content_type)
    if normalised_type not in ALLOWED_IMAGE_TYPES:
        raise ApiError(
            415,
            "unsupported_media_type",
            "Only JPEG, PNG, WebP and HEIC images are supported",
        )
    if not data:
        raise ApiError(422, "empty_image", "The uploaded image is empty")
    if len(data) > max_image_bytes:
        raise ApiError(
            413,
            "image_too_large",
            "The image exceeds the configured size limit",
            data={"max_bytes": max_image_bytes},
        )

    ctx = get_context()
    actor = actor_id or ctx.user_id
    key = _storage_key(tenant_id, visit, visit.id or visit_id)
    try:
        etag = await storage.upload_object(
            key=key,
            content_type=normalised_type,
            data=data,
        )
    except StorageUnavailableError as exc:
        raise _storage_unavailable() from exc

    repository = _attachment_repository(registry, tenant_id)
    now = datetime.now(UTC)
    try:
        attachment = await repository.create(
            VisitAttachment(
                tenant_id=tenant_id,
                visit_id=visit.id or visit_id,
                patient_id=visit.patient_id,
                filename=safe_filename,
                content_type=normalised_type,
                size_bytes=len(data),
                storage_key=key,
                status="uploaded",
                caption=caption,
                uploaded_at=now,
                uploaded_by=actor,
                etag=etag,
                created_at=now,
                created_by=actor,
            )
        )
    except Exception:
        await _delete_quietly(storage, key)
        raise
    return await attachment_response(attachment, storage)


async def list_attachments(
    registry: TenantConnectionRegistry,
    tenant_id: str,
    visit_id: str,
    *,
    limit: int,
    cursor: str | None,
    storage: Storage,
) -> tuple[list[AttachmentResponse], str | None]:
    visit = await _visit_repository(registry, tenant_id).get(visit_id)
    if visit is None:
        raise ApiError(404, "not_found", "Visit not found")
    try:
        attachments, next_cursor = await _attachment_repository(registry, tenant_id).list_for_visit(
            visit_id, limit=limit, cursor=cursor
        )
    except InvalidCursorError as exc:
        raise ApiError(400, "invalid_cursor", "The pagination cursor is invalid") from exc
    return (
        [await attachment_response(attachment, storage) for attachment in attachments],
        next_cursor,
    )


async def rotate_attachment(
    registry: TenantConnectionRegistry,
    tenant_id: str,
    visit_id: str,
    attachment_id: str,
    rotation: int,
    storage: Storage,
) -> AttachmentResponse:
    """Save a clockwise display rotation without touching the stored pixels.

    The image itself stays byte-for-byte as uploaded, so this is reversible and
    needs no re-encoding; every viewer applies `rotation` when rendering.
    """
    repository = _attachment_repository(registry, tenant_id)
    attachment = await _get_attachment(repository, attachment_id, visit_id)
    updated = await repository.update_versioned(
        attachment_id, {"rotation": rotation}, attachment.version
    )
    return await attachment_response(updated, storage)


async def delete_attachment(
    registry: TenantConnectionRegistry,
    tenant_id: str,
    visit_id: str,
    attachment_id: str,
    storage: Storage,
) -> None:
    """Remove an uploaded image from a visit and delete the stored object.

    The metadata is soft-deleted so the removal keeps its audit trail
    (`deleted_at` / `deleted_by`), which also drops it from later listings.
    """
    repository = _attachment_repository(registry, tenant_id)
    attachment = await _get_attachment(repository, attachment_id, visit_id)
    if not await repository.soft_delete(attachment_id):
        raise ApiError(404, "not_found", "Attachment not found")
    await _delete_quietly(storage, attachment.storage_key)


async def attachment_download(
    registry: TenantConnectionRegistry,
    tenant_id: str,
    visit_id: str,
    attachment_id: str,
    storage: Storage,
) -> DownloadUrlSchema:
    repository = _attachment_repository(registry, tenant_id)
    attachment = await _get_attachment(repository, attachment_id, visit_id)
    if attachment.status != "uploaded":
        raise ApiError(409, "object_not_found", "The image has not been uploaded yet")
    download = await _download_instruction(storage, attachment)
    return DownloadUrlSchema(url=download.url, expires_at=download.expires_at)


def _hash_capture_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def capture_tenant_id(token: str) -> str | None:
    """Read the tenant prefix from `{tenant_id}.{secret}` without trusting it.

    The tenant is only a lookup hint; the session must still match the token's
    hash inside that tenant's collection, so a forged prefix finds nothing.
    """
    tenant_id, _, secret = token.partition(".")
    if not tenant_id or not secret:
        return None
    try:
        ObjectId(tenant_id)
    except (InvalidId, TypeError):
        return None
    return tenant_id


async def create_capture_session(
    registry: TenantConnectionRegistry,
    tenant_id: str,
    visit_id: str,
    *,
    ttl_seconds: int,
) -> CaptureSessionResponse:
    """Mint a short-lived link token that can only add images to one visit."""
    visit = await _require_open_visit(registry, tenant_id, visit_id)
    token = f"{tenant_id}.{secrets.token_urlsafe(32)}"
    now = datetime.now(UTC)
    ctx = get_context()
    session = await _capture_repository(registry, tenant_id).create(
        AttachmentCaptureSession(
            tenant_id=tenant_id,
            token_hash=_hash_capture_token(token),
            visit_id=visit.id or visit_id,
            patient_id=visit.patient_id,
            expires_at=now + timedelta(seconds=ttl_seconds),
            created_at=now,
            created_by=ctx.user_id,
        )
    )
    return CaptureSessionResponse.from_model(session, token=token)


async def validate_capture_token(
    registry: TenantConnectionRegistry,
    tenant_id: str,
    token: str,
) -> AttachmentCaptureSession:
    """Check that a token is known, unexpired and not revoked."""
    session = await _capture_repository(registry, tenant_id).find_by_token_hash(
        _hash_capture_token(token)
    )
    if session is None:
        raise ApiError(404, "invalid_capture_link", "This photo link is not valid")
    if session.revoked_at is not None:
        raise ApiError(410, "capture_link_revoked", "This photo link was closed")
    if session.expires_at <= datetime.now(UTC):
        raise ApiError(410, "capture_link_expired", "This photo link has expired")
    return session


async def resolve_capture_session(
    registry: TenantConnectionRegistry,
    tenant_id: str,
    token: str,
) -> tuple[AttachmentCaptureSession, Visit]:
    """Validate a bearer token and return its session and still-open visit."""
    session = await validate_capture_token(registry, tenant_id, token)

    visit = await _visit_repository(registry, tenant_id).get(session.visit_id)
    if visit is None:
        raise ApiError(404, "not_found", "Visit not found")
    if visit.status != "open":
        raise ApiError(
            409,
            "visit_not_open",
            "This visit is closed, so photos can no longer be added",
        )
    return session, visit


async def capture_session_status(
    registry: TenantConnectionRegistry,
    tenant_id: str,
    token: str,
) -> CaptureSessionStatusResponse:
    """Describe the session for the phone page without exposing patient details."""
    session, visit = await resolve_capture_session(registry, tenant_id, token)
    patient = await _patient_repository(registry, tenant_id).get(visit.patient_id)
    if patient is None:
        raise ApiError(404, "not_found", "Patient not found")
    return CaptureSessionStatusResponse.from_models(session, visit, patient)


async def upload_capture_attachment(
    registry: TenantConnectionRegistry,
    tenant_id: str,
    token: str,
    *,
    filename: str | None,
    content_type: str | None,
    data: bytes,
    caption: str | None,
    storage: Storage,
    max_image_bytes: int,
) -> AttachmentResponse:
    """Store a phone image and credit it to whoever created the link."""
    session, visit = await resolve_capture_session(registry, tenant_id, token)
    response = await upload_attachment(
        registry,
        tenant_id,
        visit.id or session.visit_id,
        filename=filename,
        content_type=content_type,
        data=data,
        caption=caption,
        storage=storage,
        max_image_bytes=max_image_bytes,
        actor_id=session.created_by,
    )
    if session.id:
        await _capture_repository(registry, tenant_id).record_upload(session.id)
    return response


async def revoke_capture_session(
    registry: TenantConnectionRegistry,
    tenant_id: str,
    visit_id: str,
    session_id: str,
) -> AttachmentCaptureSession:
    """Stop a link from accepting more images (idempotent)."""
    repository = _capture_repository(registry, tenant_id)
    session = await repository.get(session_id)
    if session is None or session.visit_id != visit_id:
        raise ApiError(404, "not_found", "Capture session not found")
    if session.revoked_at is not None:
        return session
    return await repository.revoke(session_id) or session


async def revoke_capture_link(
    registry: TenantConnectionRegistry,
    tenant_id: str,
    token: str,
) -> None:
    """Retire a link from the phone itself, without needing a visit check."""
    repository = _capture_repository(registry, tenant_id)
    session = await repository.find_by_token_hash(_hash_capture_token(token))
    if session is None:
        raise ApiError(404, "invalid_capture_link", "This photo link is not valid")
    if session.revoked_at is None and session.id:
        await repository.revoke(session.id)


__all__ = [
    "ALLOWED_IMAGE_TYPES",
    "attachment_download",
    "attachment_response",
    "capture_session_status",
    "capture_tenant_id",
    "create_capture_session",
    "delete_attachment",
    "list_attachments",
    "resolve_capture_session",
    "revoke_capture_link",
    "revoke_capture_session",
    "rotate_attachment",
    "upload_attachment",
    "upload_capture_attachment",
    "validate_capture_token",
]

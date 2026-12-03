"""Image attachments on visits, uploaded through the API to Cloudflare R2."""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, File, Form, Query, UploadFile

from app.api.deps import get_app_settings, get_registry, get_storage, require_permission
from app.api.routing import ApiRouter, response_message
from app.core.config import Settings
from app.core.context import get_context
from app.core.errors import ApiError
from app.db import TenantConnectionRegistry
from app.schemas.attachment import (
    AttachmentListResponse,
    AttachmentResponse,
    AttachmentRotate,
    DownloadUrlSchema,
)
from app.schemas.attachment_capture import CaptureSessionResponse
from app.services.attachments import (
    attachment_download,
    create_capture_session,
    delete_attachment,
    list_attachments,
    revoke_capture_session,
    rotate_attachment,
    upload_attachment,
)
from app.services.storage import Storage

router = ApiRouter(tags=["visit attachments"])


def _require_tenant_id() -> str:
    tenant_id = get_context().tenant_id
    if tenant_id is None:
        raise ApiError(401, "unauthenticated", "Authentication is required")
    return tenant_id


async def _read_image(file: UploadFile, max_bytes: int) -> bytes:
    """Read at most one byte over the limit so oversized files fail fast."""
    try:
        data = await file.read(max_bytes + 1)
    finally:
        await file.close()
    if len(data) > max_bytes:
        raise ApiError(
            413,
            "image_too_large",
            "The image exceeds the configured size limit",
            data={"max_bytes": max_bytes},
        )
    return data


@router.post(
    "/visits/{visit_id}/attachments",
    status_code=201,
    dependencies=[Depends(require_permission("document:capture"))],
)
@response_message("Image uploaded successfully")
async def upload_visit_attachment(
    visit_id: str,
    file: Annotated[UploadFile, File(description="Image file to attach to the visit")],
    registry: Annotated[TenantConnectionRegistry, Depends(get_registry)],
    storage: Annotated[Storage, Depends(get_storage)],
    settings: Annotated[Settings, Depends(get_app_settings)],
    caption: Annotated[str | None, Form(max_length=500)] = None,
) -> dict[str, AttachmentResponse]:
    """Upload an image through the API and attach it to an open visit."""
    tenant_id = _require_tenant_id()
    data = await _read_image(file, settings.storage_max_image_bytes)
    attachment = await upload_attachment(
        registry,
        tenant_id,
        visit_id,
        filename=file.filename,
        content_type=file.content_type,
        data=data,
        caption=caption,
        storage=storage,
        max_image_bytes=settings.storage_max_image_bytes,
    )
    return {"attachment": attachment}


@router.post(
    "/visits/{visit_id}/capture-sessions",
    status_code=201,
    dependencies=[Depends(require_permission("document:capture"))],
)
@response_message("Phone capture link created")
async def create_visit_capture_session(
    visit_id: str,
    registry: Annotated[TenantConnectionRegistry, Depends(get_registry)],
    settings: Annotated[Settings, Depends(get_app_settings)],
) -> dict[str, CaptureSessionResponse]:
    """Mint a short-lived link a phone can use to add images to this visit."""
    tenant_id = _require_tenant_id()
    session = await create_capture_session(
        registry,
        tenant_id,
        visit_id,
        ttl_seconds=settings.attachment_capture_ttl_seconds,
    )
    return {"session": session}


@router.delete(
    "/visits/{visit_id}/capture-sessions/{session_id}",
    dependencies=[Depends(require_permission("document:capture"))],
)
@response_message("Phone capture link closed")
async def close_visit_capture_session(
    visit_id: str,
    session_id: str,
    registry: Annotated[TenantConnectionRegistry, Depends(get_registry)],
) -> dict[str, bool]:
    """Stop the link from accepting more images."""
    tenant_id = _require_tenant_id()
    await revoke_capture_session(registry, tenant_id, visit_id, session_id)
    return {"revoked": True}


@router.get(
    "/visits/{visit_id}/attachments",
    dependencies=[Depends(require_permission("document:read"))],
)
@response_message("Visit images retrieved successfully")
async def get_visit_attachments(
    visit_id: str,
    registry: Annotated[TenantConnectionRegistry, Depends(get_registry)],
    storage: Annotated[Storage, Depends(get_storage)],
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    cursor: str | None = None,
) -> AttachmentListResponse:
    """List a visit's images oldest first, each with a usable URL."""
    tenant_id = _require_tenant_id()
    attachments, next_cursor = await list_attachments(
        registry,
        tenant_id,
        visit_id,
        limit=limit,
        cursor=cursor,
        storage=storage,
    )
    return AttachmentListResponse(attachments=attachments, next_cursor=next_cursor)


@router.get(
    "/visits/{visit_id}/attachments/{attachment_id}/url",
    dependencies=[Depends(require_permission("document:read"))],
)
@response_message("Image download URL generated successfully")
async def get_visit_attachment_url(
    visit_id: str,
    attachment_id: str,
    registry: Annotated[TenantConnectionRegistry, Depends(get_registry)],
    storage: Annotated[Storage, Depends(get_storage)],
) -> dict[str, DownloadUrlSchema]:
    """Return a fresh short-lived download URL for an uploaded image."""
    tenant_id = _require_tenant_id()
    download = await attachment_download(
        registry,
        tenant_id,
        visit_id,
        attachment_id,
        storage,
    )
    return {"download": download}


@router.patch(
    "/visits/{visit_id}/attachments/{attachment_id}",
    dependencies=[Depends(require_permission("document:capture"))],
)
@response_message("Image orientation updated successfully")
async def rotate_visit_attachment(
    visit_id: str,
    attachment_id: str,
    body: AttachmentRotate,
    registry: Annotated[TenantConnectionRegistry, Depends(get_registry)],
    storage: Annotated[Storage, Depends(get_storage)],
) -> dict[str, AttachmentResponse]:
    """Rotate how an image is displayed without re-encoding the stored file."""
    tenant_id = _require_tenant_id()
    attachment = await rotate_attachment(
        registry,
        tenant_id,
        visit_id,
        attachment_id,
        body.rotation,
        storage,
    )
    return {"attachment": attachment}


@router.delete(
    "/visits/{visit_id}/attachments/{attachment_id}",
    dependencies=[Depends(require_permission("document:capture"))],
)
@response_message("Image deleted successfully")
async def delete_visit_attachment(
    visit_id: str,
    attachment_id: str,
    registry: Annotated[TenantConnectionRegistry, Depends(get_registry)],
    storage: Annotated[Storage, Depends(get_storage)],
) -> dict[str, bool]:
    """Delete an uploaded image and its stored object."""
    tenant_id = _require_tenant_id()
    await delete_attachment(registry, tenant_id, visit_id, attachment_id, storage)
    return {"deleted": True}


__all__ = ["router"]

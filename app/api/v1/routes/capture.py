"""Public, tokenised endpoints used by a phone that is adding images to a visit.

These routes intentionally have no session-auth dependency: the bearer token in
the path is the credential. It is scoped to one visit, stored only as a hash and
expires after a short window. Every tenant-scoped read still goes through the
usual repositories, with the tenant taken from the token and verified against
the hash inside that tenant's collection.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, File, Form, UploadFile

from app.api.deps import get_app_settings, get_registry, get_storage
from app.api.routing import ApiRouter, response_message
from app.core.config import Settings
from app.core.context import RequestContext, get_context, set_context
from app.core.errors import ApiError
from app.db import TenantConnectionRegistry, TenantStore
from app.schemas.attachment import AttachmentResponse
from app.schemas.attachment_capture import CaptureSessionStatusResponse
from app.services.attachments import (
    capture_session_status,
    capture_tenant_id,
    revoke_capture_link,
    upload_capture_attachment,
    validate_capture_token,
)
from app.services.storage import Storage

router = ApiRouter(tags=["capture links"])


async def require_capture_tenant(
    token: str,
    registry: Annotated[TenantConnectionRegistry, Depends(get_registry)],
) -> str:
    """Authenticate the link, then scope the request to its tenant."""
    tenant_id = capture_tenant_id(token)
    if tenant_id is None:
        raise ApiError(404, "invalid_capture_link", "This photo link is not valid")

    ctx = get_context()
    set_context(
        RequestContext(
            tenant_id=tenant_id,
            request_id=ctx.request_id,
            ip=ctx.ip,
            device_info=ctx.device_info,
        )
    )

    tenant = await TenantStore(registry).get_by_id(tenant_id)
    if tenant is None or tenant.status != "active":
        raise ApiError(404, "invalid_capture_link", "This photo link is not valid")
    await validate_capture_token(registry, tenant_id, token)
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


@router.get("/capture/{token}")
@response_message("Photo link is valid")
async def get_capture_link(
    token: str,
    registry: Annotated[TenantConnectionRegistry, Depends(get_registry)],
    tenant_id: Annotated[str, Depends(require_capture_tenant)],
) -> CaptureSessionStatusResponse:
    """Describe the visit so the phone page can confirm it has the right link."""
    return await capture_session_status(registry, tenant_id, token)


@router.post("/capture/{token}/attachments", status_code=201)
@response_message("Image uploaded successfully")
async def upload_capture_image(
    token: str,
    file: Annotated[UploadFile, File(description="Image taken on the phone")],
    registry: Annotated[TenantConnectionRegistry, Depends(get_registry)],
    storage: Annotated[Storage, Depends(get_storage)],
    settings: Annotated[Settings, Depends(get_app_settings)],
    tenant_id: Annotated[str, Depends(require_capture_tenant)],
    caption: Annotated[str | None, Form(max_length=500)] = None,
) -> dict[str, AttachmentResponse]:
    """Add one image to the visit the link was minted for."""
    data = await _read_image(file, settings.storage_max_image_bytes)
    attachment = await upload_capture_attachment(
        registry,
        tenant_id,
        token,
        filename=file.filename,
        content_type=file.content_type,
        data=data,
        caption=caption,
        storage=storage,
        max_image_bytes=settings.storage_max_image_bytes,
    )
    return {"attachment": attachment}


@router.delete("/capture/{token}")
@response_message("Photo link closed")
async def close_capture_link(
    token: str,
    registry: Annotated[TenantConnectionRegistry, Depends(get_registry)],
    tenant_id: Annotated[str, Depends(require_capture_tenant)],
) -> dict[str, bool]:
    """Let the phone retire the link as soon as it is finished."""
    await revoke_capture_link(registry, tenant_id, token)
    return {"closed": True}


__all__ = ["router"]

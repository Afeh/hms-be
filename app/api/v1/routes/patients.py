"""Patient registration, lookup and update (plan §19, sprint S001)."""

from __future__ import annotations

from datetime import date
from typing import Annotated

from fastapi import Depends, File, Header, Query, Response, UploadFile

from app.api.deps import get_app_settings, get_registry, get_storage, require_permission
from app.api.routing import ApiRouter, response_message
from app.core.config import Settings
from app.core.context import get_context
from app.core.errors import ApiError
from app.db import TenantConnectionRegistry
from app.models.patient import PatientStatus
from app.schemas.patient import (
    PatientCreate,
    PatientListResponse,
    PatientResponse,
    PatientSort,
    PatientUpdate,
)
from app.services.patients import (
    get_patient,
    list_patients,
    patient_list_item,
    patient_response,
    read_patient_photo,
    register_patient,
    remove_patient_photo,
    set_patient_photo,
    update_patient,
)
from app.services.storage import Storage
from app.utils.etag import require_version, set_etag

router = ApiRouter(prefix="/patients", tags=["patients"])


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
    "",
    status_code=201,
    dependencies=[Depends(require_permission("patient:create"))],
)
@response_message("Patient registered successfully")
async def create_patient(
    body: PatientCreate,
    response: Response,
    registry: Annotated[TenantConnectionRegistry, Depends(get_registry)],
) -> dict[str, PatientResponse]:
    """Register a patient and allocate the tenant's next patient number."""
    tenant_id = _require_tenant_id()
    patient = await register_patient(body, registry, tenant_id)
    set_etag(response, patient.version)
    return {"patient": patient_response(patient)}


@router.get(
    "",
    dependencies=[Depends(require_permission("patient:read"))],
)
@response_message("Patients retrieved successfully")
async def get_patients(
    registry: Annotated[TenantConnectionRegistry, Depends(get_registry)],
    status: PatientStatus | None = None,
    q: Annotated[str | None, Query(max_length=100, description="Directory search")] = None,
    registered_from: date | None = None,
    registered_to: date | None = None,
    sort: PatientSort = "-registration_date",
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    cursor: str | None = None,
) -> PatientListResponse:
    """List the caller tenant's patients with status/date filters and a search."""
    tenant_id = _require_tenant_id()
    patients, next_cursor, total = await list_patients(
        registry,
        tenant_id,
        status=status,
        search=q,
        registered_from=registered_from,
        registered_to=registered_to,
        sort=sort,
        limit=limit,
        cursor=cursor,
    )
    return PatientListResponse(
        patients=[patient_list_item(patient) for patient in patients],
        next_cursor=next_cursor,
        total=total,
    )


@router.get(
    "/{patient_id}",
    dependencies=[Depends(require_permission("patient:read"))],
)
@response_message("Patient retrieved successfully")
async def get_patient_by_id(
    patient_id: str,
    response: Response,
    registry: Annotated[TenantConnectionRegistry, Depends(get_registry)],
) -> dict[str, PatientResponse]:
    """Return one patient from the caller's tenant."""
    tenant_id = _require_tenant_id()
    patient = await get_patient(registry, tenant_id, patient_id)
    set_etag(response, patient.version)
    return {"patient": patient_response(patient)}


@router.post(
    "/{patient_id}/photo",
    dependencies=[Depends(require_permission("patient:update"))],
)
@response_message("Patient photo uploaded successfully")
async def upload_patient_photo(
    patient_id: str,
    file: Annotated[UploadFile, File(description="Patient registration photo")],
    registry: Annotated[TenantConnectionRegistry, Depends(get_registry)],
    storage: Annotated[Storage, Depends(get_storage)],
    settings: Annotated[Settings, Depends(get_app_settings)],
) -> dict[str, PatientResponse]:
    """Upload or replace a patient's registration photo."""
    tenant_id = _require_tenant_id()
    data = await _read_image(file, settings.storage_max_image_bytes)
    patient = await set_patient_photo(
        registry,
        tenant_id,
        patient_id,
        content_type=file.content_type,
        data=data,
        storage=storage,
        max_image_bytes=settings.storage_max_image_bytes,
    )
    return {"patient": patient_response(patient)}


@router.delete(
    "/{patient_id}/photo",
    dependencies=[Depends(require_permission("patient:update"))],
)
@response_message("Patient photo removed successfully")
async def delete_patient_photo(
    patient_id: str,
    registry: Annotated[TenantConnectionRegistry, Depends(get_registry)],
    storage: Annotated[Storage, Depends(get_storage)],
) -> dict[str, PatientResponse]:
    """Remove a patient's registration photo."""
    tenant_id = _require_tenant_id()
    patient = await remove_patient_photo(registry, tenant_id, patient_id, storage)
    return {"patient": patient_response(patient)}


@router.get(
    "/{patient_id}/photo",
    dependencies=[Depends(require_permission("patient:read"))],
    response_class=Response,
)
async def get_patient_photo(
    patient_id: str,
    registry: Annotated[TenantConnectionRegistry, Depends(get_registry)],
    storage: Annotated[Storage, Depends(get_storage)],
) -> Response:
    """Stream a patient's photo to an authenticated caller."""
    tenant_id = _require_tenant_id()
    photo, content_type, updated_at = await read_patient_photo(
        registry, tenant_id, patient_id, storage
    )
    etag = f'"{int(updated_at.timestamp())}"'
    return Response(
        content=photo.data,
        media_type=content_type,
        headers={
            "Cache-Control": "private, max-age=300",
            "Content-Disposition": "inline",
            "ETag": etag,
        },
    )


@router.patch(
    "/{patient_id}",
    dependencies=[Depends(require_permission("patient:update"))],
)
@response_message("Patient updated successfully")
async def patch_patient(
    patient_id: str,
    body: PatientUpdate,
    response: Response,
    registry: Annotated[TenantConnectionRegistry, Depends(get_registry)],
    if_match: Annotated[str | None, Header(alias="if-match")] = None,
) -> dict[str, PatientResponse]:
    """Update editable demographics with an ``If-Match`` version check."""
    tenant_id = _require_tenant_id()
    expected_version = require_version(if_match)
    patient = await update_patient(
        registry,
        tenant_id,
        patient_id,
        body,
        expected_version,
    )
    set_etag(response, patient.version)
    return {"patient": patient_response(patient)}


__all__ = ["router"]

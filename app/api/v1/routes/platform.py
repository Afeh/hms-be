"""Platform administration routes (plan §25).

Every route here is outside the tenant realm: ``/platform`` resolves a platform
user, never a tenant membership, and cannot read patient data. Writes are limited
to the ``platform_admin`` role.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import Depends, Request

from app.api.platform_deps import get_current_platform_user, require_platform_admin
from app.api.routing import ApiRouter, response_message
from app.core.config import Settings
from app.core.rate_limit import rate_limit
from app.db import TenantConnectionRegistry
from app.models.platform_user import PlatformUser
from app.schemas.platform import (
    PlatformLoginRequest,
    PlatformLoginResponse,
    PlatformNameOut,
    PlatformRoleListResponse,
    PlatformRoleOut,
    PlatformStaffCreate,
    PlatformStaffListResponse,
    PlatformTenantCreate,
    PlatformTenantCreateResponse,
    PlatformTenantListResponse,
    PlatformUserOut,
)
from app.services import platform as platform_service

router = ApiRouter(prefix="/platform", tags=["platform"])


async def _platform_login_rate_limit(request: Request) -> None:
    """Apply the configured per-IP login quota to the platform realm."""
    settings: Settings = request.app.state.settings
    limiter = rate_limit(
        "platform_login_ip",
        limit=settings.rate_limit_login_ip,
        window_seconds=settings.rate_limit_window_seconds,
    )
    await limiter(request, request.app.state.redis)


def _platform_user_out(user: PlatformUser) -> PlatformUserOut:
    return PlatformUserOut(
        id=user.id or "",
        email=user.email,
        name=PlatformNameOut(given=user.name.given, family=user.name.family),
        roles=list(user.roles),
    )


@router.post("/auth/login", dependencies=[Depends(_platform_login_rate_limit)])
@response_message("Platform login successful")
async def platform_login(
    body: PlatformLoginRequest,
    request: Request,
) -> PlatformLoginResponse:
    """Authenticate a platform user and issue a platform-realm access token."""
    registry: TenantConnectionRegistry = request.app.state.registry
    settings: Settings = request.app.state.settings
    user, token, expires_in = await platform_service.login_platform_user(
        registry,
        settings,
        email=str(body.email),
        password=body.password,
    )
    return PlatformLoginResponse(
        access_token=token,
        expires_in=expires_in,
        user=_platform_user_out(user),
    )


@router.get("/auth/me")
@response_message("Platform profile retrieved successfully")
async def platform_me(
    user: Annotated[PlatformUser, Depends(get_current_platform_user)],
) -> PlatformUserOut:
    """Return the signed-in platform user."""
    return _platform_user_out(user)


@router.get("/tenants")
@response_message("Hospitals retrieved successfully")
async def list_tenants(
    request: Request,
    user: Annotated[PlatformUser, Depends(get_current_platform_user)],
) -> dict[str, Any]:
    """List every hospital on the platform with staff and patient counts."""
    del user  # any platform user may read the hospital registry
    registry: TenantConnectionRegistry = request.app.state.registry
    tenants = await platform_service.list_tenants(registry)
    return PlatformTenantListResponse(tenants=tenants).model_dump()


@router.post("/tenants", status_code=201)
@response_message("Hospital created successfully")
async def create_tenant(
    body: PlatformTenantCreate,
    request: Request,
    actor: Annotated[PlatformUser, Depends(require_platform_admin)],
) -> dict[str, Any]:
    """Provision a hospital: config, default roles and an optional first admin."""
    registry: TenantConnectionRegistry = request.app.state.registry
    tenant, admin = await platform_service.provision_tenant(registry, payload=body, actor=actor)
    return PlatformTenantCreateResponse(tenant=tenant, admin=admin).model_dump()


@router.get("/tenants/{tenant_id}/roles")
@response_message("Roles retrieved successfully")
async def list_tenant_roles(
    tenant_id: str,
    request: Request,
    user: Annotated[PlatformUser, Depends(get_current_platform_user)],
) -> dict[str, Any]:
    """List a hospital's roles so staff can be provisioned against one."""
    del user
    registry: TenantConnectionRegistry = request.app.state.registry
    roles = await platform_service.list_tenant_roles(registry, tenant_id)
    return PlatformRoleListResponse(roles=[PlatformRoleOut(**role) for role in roles]).model_dump()


@router.get("/tenants/{tenant_id}/staff")
@response_message("Staff retrieved successfully")
async def list_tenant_staff(
    tenant_id: str,
    request: Request,
    user: Annotated[PlatformUser, Depends(get_current_platform_user)],
) -> dict[str, Any]:
    """List a hospital's staff members and their roles."""
    del user
    registry: TenantConnectionRegistry = request.app.state.registry
    staff = await platform_service.list_tenant_staff(registry, tenant_id)
    return PlatformStaffListResponse(staff=staff).model_dump()


@router.post("/tenants/{tenant_id}/staff", status_code=201)
@response_message("Staff member created successfully")
async def create_tenant_staff(
    tenant_id: str,
    body: PlatformStaffCreate,
    request: Request,
    actor: Annotated[PlatformUser, Depends(require_platform_admin)],
) -> dict[str, Any]:
    """Create a staff account and membership inside the hospital."""
    registry: TenantConnectionRegistry = request.app.state.registry
    staff = await platform_service.create_staff(
        registry, tenant_id=tenant_id, payload=body, actor=actor
    )
    return {"staff": staff.model_dump()}


@router.delete("/tenants/{tenant_id}/staff/{user_id}")
@response_message("Staff member removed successfully")
async def remove_tenant_staff(
    tenant_id: str,
    user_id: str,
    request: Request,
    actor: Annotated[PlatformUser, Depends(require_platform_admin)],
) -> dict[str, Any]:
    """Remove a hospital staff member and revoke their access."""
    registry: TenantConnectionRegistry = request.app.state.registry
    staff = await platform_service.remove_staff(
        registry, tenant_id=tenant_id, user_id=user_id, actor=actor
    )
    return {"staff": staff.model_dump()}


__all__ = ["router"]

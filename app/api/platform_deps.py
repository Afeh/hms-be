"""Authentication dependency for the platform administration realm (plan §25).

Platform routes never resolve a tenant: the dependency reads a platform token,
loads the ``platform_users`` document and returns it. Tenant routes use
``app.api.deps.get_current_user`` instead, so the two realms cannot be mixed.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, Request

from app.api.deps import get_bearer_token
from app.core.context import RequestContext, get_context, set_context
from app.core.errors import ApiError
from app.core.platform_security import PlatformTokenError, decode_platform_token
from app.db import TenantConnectionRegistry
from app.db.platform_users import PlatformUserRepository
from app.models.platform_user import PlatformUser

PLATFORM_ADMIN_ROLE = "platform_admin"


async def get_current_platform_user(
    request: Request,
    token: Annotated[str, Depends(get_bearer_token)],
) -> PlatformUser:
    """Resolve a platform bearer token into an active platform user."""
    settings = request.app.state.settings
    try:
        claims = decode_platform_token(token, settings)
    except PlatformTokenError as exc:
        raise ApiError(
            401, "invalid_or_expired_token", "Platform access token is invalid or expired"
        ) from exc

    registry: TenantConnectionRegistry = request.app.state.registry
    user = await PlatformUserRepository(registry).get(claims.platform_user_id)
    if user is None or not user.is_active:
        raise ApiError(401, "invalid_or_expired_token", "Platform access token is invalid")

    existing = get_context()
    set_context(
        RequestContext(
            tenant_id=None,
            request_id=existing.request_id,
            user_id=user.id,
            permissions=frozenset(),
            ip=existing.ip,
            device_info=existing.device_info,
        )
    )
    return user


async def require_platform_admin(
    user: Annotated[PlatformUser, Depends(get_current_platform_user)],
) -> PlatformUser:
    """Restrict an endpoint to platform users holding the admin role."""
    if PLATFORM_ADMIN_ROLE not in user.roles:
        raise ApiError(403, "forbidden", "Platform administrator role required")
    return user


__all__ = ["PLATFORM_ADMIN_ROLE", "get_current_platform_user", "require_platform_admin"]

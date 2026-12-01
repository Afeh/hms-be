"""Staff display-name lookups for audit fields such as ``recorded_by``."""

from __future__ import annotations

from app.db.client import TenantConnectionRegistry
from app.db.identities import IdentityRepository
from app.db.indexes import USERS_COLLECTION
from app.db.users import UserRepository
from app.models.identity import Identity
from app.models.user import User


def staff_display_name(user: User, identity: Identity | None) -> str | None:
    """A member's preferred display name, falling back to their identity name."""
    if user.display_name:
        return user.display_name
    if identity is None:
        return None
    given = " ".join(identity.name.given)
    return f"{given} {identity.name.family}".strip() or None


async def staff_display_names(
    registry: TenantConnectionRegistry,
    tenant_id: str,
    user_ids: set[str],
) -> dict[str, str]:
    """Resolve active or historical member IDs to names in two queries."""
    users = await UserRepository(
        registry.collection(tenant_id, USERS_COLLECTION)
    ).find_by_ids(user_ids)
    identities = await IdentityRepository(registry).find_by_ids(
        {user.identity_id for user in users if user.identity_id}
    )
    identities_by_id = {identity.id: identity for identity in identities}

    names: dict[str, str] = {}
    for user in users:
        if user.id is None:
            continue
        name = staff_display_name(
            user,
            identities_by_id.get(user.identity_id) if user.identity_id else None,
        )
        if name is not None:
            names[user.id] = name
    return names


__all__ = ["staff_display_name", "staff_display_names"]

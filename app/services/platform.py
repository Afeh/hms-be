"""Platform administration service: tenant provisioning and staff creation.

Nothing here runs inside a tenant context. Every tenant-owned write therefore
goes through an explicit ``run_as_system`` reason, which the tenant guard logs;
platform routes can never accidentally inherit a tenant scope because the
platform realm resolves no tenant at all (plan §25).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from bson import ObjectId
from pymongo import DESCENDING

from app.core.config import Settings
from app.core.errors import ApiError
from app.core.permissions import DEFAULT_ROLE_TEMPLATES
from app.core.platform_security import PlatformTokenClaims, encode_platform_token
from app.core.security import dummy_password_hash, hash_password, verify_password
from app.db import IdentityRepository, TenantConnectionRegistry, TenantStore
from app.db.identities import normalize_email
from app.db.indexes import PATIENTS_COLLECTION, ROLES_COLLECTION, USERS_COLLECTION
from app.db.platform_users import PlatformUserRepository, write_platform_audit
from app.db.tenancy import run_as_system
from app.db.tenant_configs import TENANT_CONFIGS_COLLECTION
from app.models.identity import Identity, PersonName
from app.models.platform_user import PlatformUser
from app.models.tenant import Tenant
from app.models.tenant_config import BrandingConfig, PatientIdFormat, SecurityConfig, TenantConfig
from app.models.tenant_config import VisitTypeConfig as VisitTypeConfigModel
from app.schemas.envelope import ErrorDetail
from app.schemas.platform import (
    PlatformName,
    PlatformNameOut,
    PlatformStaffCreate,
    PlatformStaffOut,
    PlatformTenantCreate,
    PlatformTenantOut,
)
from app.services.sessions import revoke_all_for_identity

INVALID_CREDENTIALS = "Invalid email or password"

#: Visit types a freshly provisioned hospital starts with (mirrors the dev seed).
DEFAULT_VISIT_TYPES: tuple[dict[str, Any], ...] = (
    {"key": "outpatient", "label": "Outpatient"},
    {"key": "inpatient", "label": "Inpatient"},
    {"key": "emergency", "label": "Emergency"},
)


# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------


async def login_platform_user(
    registry: TenantConnectionRegistry,
    settings: Settings,
    *,
    email: str,
    password: str,
) -> tuple[PlatformUser, str, int]:
    """Authenticate a platform user and issue a platform-realm access token."""
    repository = PlatformUserRepository(registry)
    user = await repository.find_by_email(normalize_email(email))

    if user is None:
        # Burn a verification so an unknown email costs the same as a wrong password.
        verify_password(password, dummy_password_hash())
        raise ApiError(401, "invalid_credentials", INVALID_CREDENTIALS)

    check = verify_password(password, user.password_hash or dummy_password_hash())
    if not check.valid or not user.is_active:
        if user.id is not None:
            await repository.record_failed_login(user.id)
        raise ApiError(401, "invalid_credentials", INVALID_CREDENTIALS)

    if user.id is None:
        raise ApiError(401, "invalid_credentials", INVALID_CREDENTIALS)

    if check.needs_rehash:
        updated = await repository.update(user.id, {"password_hash": hash_password(password)})
        if updated is not None:
            user = updated

    platform_user_id = user.id
    if platform_user_id is None:
        raise ApiError(401, "invalid_credentials", INVALID_CREDENTIALS)

    token, expires_in = encode_platform_token(
        settings,
        PlatformTokenClaims(platform_user_id=platform_user_id, roles=tuple(user.roles)),
    )
    await repository.mark_login(platform_user_id)
    await write_platform_audit(
        registry,
        actor_id=user.id,
        actor_email=user.email,
        action="platform.login",
    )
    return user, token, expires_in


# ---------------------------------------------------------------------------
# Tenants
# ---------------------------------------------------------------------------


async def list_tenants(registry: TenantConnectionRegistry) -> list[PlatformTenantOut]:
    """Every tenant with coarse counts — never any patient data."""
    documents = [
        document async for document in registry.database["tenants"].find({}).sort("slug", 1)
    ]
    tenants: list[PlatformTenantOut] = []
    for document in documents:
        tenant = Tenant.model_validate(document)
        users, patients = await _tenant_counts(registry, tenant.id or "")
        tenants.append(_tenant_out(tenant, users=users, patients=patients))
    return tenants


async def get_tenant(registry: TenantConnectionRegistry, tenant_id: str) -> Tenant:
    """Load a tenant or raise ``404``."""
    tenant = await TenantStore(registry).get_by_id(tenant_id)
    if tenant is None:
        raise ApiError(404, "not_found", "Hospital not found")
    return tenant


async def provision_tenant(
    registry: TenantConnectionRegistry,
    *,
    payload: PlatformTenantCreate,
    actor: PlatformUser,
    now: datetime | None = None,
) -> tuple[PlatformTenantOut, PlatformStaffOut | None]:
    """Create a hospital with its config, default roles and optional first admin."""
    now = now or datetime.now(UTC)
    store = TenantStore(registry)

    if await store.get_by_slug(payload.slug) is not None:
        raise ApiError(
            409,
            "slug_taken",
            "That hospital slug is already in use",
            errors=[ErrorDetail(field="slug", message="slug is already taken")],
        )

    tenant = await store.create(
        Tenant(
            name=payload.name,
            slug=payload.slug,
            code=payload.code,
            status="active",
            plan=payload.plan,
            country=payload.country,
            timezone=payload.timezone,
            created_at=now,
            created_by=actor.email,
        )
    )
    tenant_id = tenant.id or ""
    if not tenant_id:
        raise ApiError(500, "internal_error", "The hospital record could not be created")

    await _provision_config(registry, tenant_id, payload, now=now)
    await _provision_roles(registry, tenant_id, now=now)

    admin: PlatformStaffOut | None = None
    if payload.admin is not None:
        admin = await create_staff(
            registry, tenant_id=tenant_id, payload=payload.admin, actor=actor, now=now
        )

    await write_platform_audit(
        registry,
        actor_id=actor.id,
        actor_email=actor.email,
        action="platform.tenant.create",
        target_tenant_id=tenant_id,
        detail={"slug": payload.slug, "plan": payload.plan},
    )
    users, patients = await _tenant_counts(registry, tenant_id)
    return _tenant_out(tenant, users=users, patients=patients), admin


# ---------------------------------------------------------------------------
# Staff
# ---------------------------------------------------------------------------


async def list_tenant_roles(
    registry: TenantConnectionRegistry, tenant_id: str
) -> list[dict[str, Any]]:
    """The tenant's roles, for the staff-provisioning picker."""
    await get_tenant(registry, tenant_id)
    documents = [
        document
        async for document in registry.database[ROLES_COLLECTION]
        .find({"tenant_id": tenant_id, "deleted_at": None})
        .sort("key", 1)
    ]
    return [
        {
            "key": str(document.get("key", "")),
            "name": str(document.get("name", "")),
            "mfa_required": bool(document.get("mfa_required")),
        }
        for document in documents
    ]


async def list_tenant_staff(
    registry: TenantConnectionRegistry, tenant_id: str
) -> list[PlatformStaffOut]:
    """Every membership in a tenant with its identity name and role keys."""
    await get_tenant(registry, tenant_id)
    users = [
        document
        async for document in registry.database[USERS_COLLECTION]
        .find({"tenant_id": tenant_id, "deleted_at": None})
        .sort("created_at", DESCENDING)
    ]
    if not users:
        return []

    identity_ids = {str(user["identity_id"]) for user in users if user.get("identity_id")}
    identities = {
        identity.id: identity
        for identity in await IdentityRepository(registry).find_by_ids(identity_ids)
    }

    role_ids = {str(role_id) for user in users for role_id in (user.get("role_ids") or [])}
    roles = await _roles_by_id(registry, tenant_id, role_ids)

    staff: list[PlatformStaffOut] = []
    for user in users:
        identity = identities.get(str(user.get("identity_id")))
        name = (
            PersonName.model_validate(identity.name)
            if identity is not None
            else PersonName(given=["Unknown"], family="")
        )
        staff.append(
            PlatformStaffOut(
                id=str(user["_id"]),
                identity_id=str(user.get("identity_id") or "") or None,
                email=identity.email if identity is not None else "",
                name=PlatformNameOut(given=name.given, family=name.family),
                role_keys=[
                    roles[str(role_id)]["key"]
                    for role_id in (user.get("role_ids") or [])
                    if str(role_id) in roles
                ],
                status=str(user.get("status", "active")),
                created_at=user.get("created_at"),
            )
        )
    return staff


async def create_staff(
    registry: TenantConnectionRegistry,
    *,
    tenant_id: str,
    payload: PlatformStaffCreate,
    actor: PlatformUser,
    now: datetime | None = None,
) -> PlatformStaffOut:
    """Create a global identity (or reuse one) and an active tenant membership."""
    now = now or datetime.now(UTC)
    await get_tenant(registry, tenant_id)

    role = await _role_by_key(registry, tenant_id, payload.role_key)
    if role is None:
        raise ApiError(
            422,
            "unknown_role",
            f"Role {payload.role_key!r} does not exist in this hospital",
            errors=[ErrorDetail(field="role_key", message="unknown role")],
        )

    email = str(payload.email)
    email_normalized = normalize_email(email)
    identities = IdentityRepository(registry)
    identity = await identities.find_by_email(email_normalized)

    if identity is not None and identity.id is not None:
        existing = await _active_membership(registry, identity.id)
        if existing is not None:
            raise ApiError(
                409,
                "conflict",
                "An active account with this email already exists",
                errors=[ErrorDetail(field="email", message="email is already in use")],
            )
        identity = await identities.update(
            identity.id,
            {
                "password_hash": hash_password(payload.password),
                "password_changed_at": now,
                "email_verified_at": now,
            },
        )
    else:
        identity = await identities.create(
            Identity(
                email=email,
                email_normalized=email_normalized,
                name=_person_name(payload.name),
                phone=payload.phone,
                password_hash=hash_password(payload.password),
                password_changed_at=now,
                email_verified_at=now,
                created_at=now,
            )
        )

    if identity is None or identity.id is None:
        raise ApiError(500, "internal_error", "The staff account could not be created")

    user_document = {
        "tenant_id": tenant_id,
        "identity_id": identity.id,
        "role_ids": [str(role["_id"])],
        "perm_version": 1,
        "status": "active",
        "professional": None,
        "display_name": payload.display_name,
        "created_at": now,
        "created_by": actor.email,
        "version": 1,
    }
    with run_as_system(f"platform: create staff in tenant {tenant_id}"):
        result = await registry.database[USERS_COLLECTION].insert_one(user_document)

    await write_platform_audit(
        registry,
        actor_id=actor.id,
        actor_email=actor.email,
        action="platform.staff.create",
        target_tenant_id=tenant_id,
        target_user_id=str(result.inserted_id),
        detail={"role": payload.role_key},
    )

    return PlatformStaffOut(
        id=str(result.inserted_id),
        identity_id=identity.id,
        email=identity.email,
        name=PlatformNameOut(given=identity.name.given, family=identity.name.family),
        role_keys=[str(role["key"])],
        status="active",
        created_at=now,
    )


async def remove_staff(
    registry: TenantConnectionRegistry,
    *,
    tenant_id: str,
    user_id: str,
    actor: PlatformUser,
    now: datetime | None = None,
) -> PlatformStaffOut:
    """Soft-remove a membership and revoke every credential it still holds.

    The row is kept for audit history: ``status`` becomes ``removed`` and
    ``deleted_at`` hides it from listings, sign-in and permission checks.
    """
    now = now or datetime.now(UTC)
    target = next(
        (member for member in await list_tenant_staff(registry, tenant_id) if member.id == user_id),
        None,
    )
    object_id = _object_id(user_id)
    if target is None or object_id is None:
        raise ApiError(404, "not_found", "Staff member not found")

    with run_as_system(f"platform: remove staff from tenant {tenant_id}"):
        document = await registry.database[USERS_COLLECTION].find_one_and_update(
            {"_id": object_id, "tenant_id": tenant_id, "deleted_at": None},
            {
                "$set": {
                    "status": "removed",
                    "removed_at": now,
                    "removed_by": actor.email,
                    "deleted_at": now,
                    "deleted_by": actor.email,
                    "updated_at": now,
                },
                "$inc": {"version": 1, "perm_version": 1},
            },
            return_document=True,
        )
    if document is None:
        raise ApiError(404, "not_found", "Staff member not found")

    if target.identity_id:
        # Revoking the identity's sessions also stops refresh-token reuse; any
        # outstanding access token stops working because the membership is gone.
        await revoke_all_for_identity(registry, target.identity_id, reason="admin", now=now)

    await write_platform_audit(
        registry,
        actor_id=actor.id,
        actor_email=actor.email,
        action="platform.staff.remove",
        target_tenant_id=tenant_id,
        target_user_id=user_id,
        detail={"email": target.email, "roles": target.role_keys},
    )
    return target.model_copy(update={"status": "removed"})


# ---------------------------------------------------------------------------
# Provisioning helpers
# ---------------------------------------------------------------------------


async def _provision_config(
    registry: TenantConnectionRegistry,
    tenant_id: str,
    payload: PlatformTenantCreate,
    *,
    now: datetime,
) -> None:
    """Write the hospital's starting configuration document."""
    config = TenantConfig(
        tenant_id=tenant_id,
        branding=BrandingConfig(display_name=payload.name),
        patient_id_format=PatientIdFormat(prefix=payload.code),
        visit_types=[
            VisitTypeConfigModel(key=item["key"], label=item["label"])
            for item in DEFAULT_VISIT_TYPES
        ],
        security=SecurityConfig(password_min_length=12),
        created_at=now,
        created_by=payload.admin.email if payload.admin else None,
    )
    with run_as_system(f"platform: provision config for tenant {tenant_id}"):
        await registry.database[TENANT_CONFIGS_COLLECTION].insert_one(
            config.model_dump(by_alias=True, exclude_none=True)
        )


async def _provision_roles(
    registry: TenantConnectionRegistry,
    tenant_id: str,
    *,
    now: datetime,
) -> None:
    """Insert the code-owned default role templates for a new hospital."""
    documents = [
        {
            "tenant_id": tenant_id,
            "key": template.key,
            "name": template.name,
            "permissions": sorted(permission.value for permission in template.permissions),
            "is_system": True,
            "mfa_required": template.mfa_required,
            "created_at": now,
            "version": 1,
        }
        for template in DEFAULT_ROLE_TEMPLATES
    ]
    with run_as_system(f"platform: provision roles for tenant {tenant_id}"):
        await registry.database[ROLES_COLLECTION].insert_many(documents)


async def _tenant_counts(registry: TenantConnectionRegistry, tenant_id: str) -> tuple[int, int]:
    """Count active staff and patients without reading any patient fields."""
    users = await registry.database[USERS_COLLECTION].count_documents(
        {"tenant_id": tenant_id, "deleted_at": None}
    )
    patients = await registry.database[PATIENTS_COLLECTION].count_documents(
        {"tenant_id": tenant_id, "deleted_at": None}
    )
    return users, patients


async def _role_by_key(
    registry: TenantConnectionRegistry, tenant_id: str, key: str
) -> dict[str, Any] | None:
    return await registry.database[ROLES_COLLECTION].find_one(
        {"tenant_id": tenant_id, "key": key, "deleted_at": None}
    )


async def _roles_by_id(
    registry: TenantConnectionRegistry, tenant_id: str, role_ids: set[str]
) -> dict[str, dict[str, Any]]:
    if not role_ids:
        return {}
    object_ids = [ObjectId(role_id) for role_id in role_ids if ObjectId.is_valid(role_id)]
    if not object_ids:
        return {}
    documents = (
        await registry.database[ROLES_COLLECTION]
        .find({"tenant_id": tenant_id, "_id": {"$in": object_ids}})
        .to_list(length=len(object_ids))
    )
    return {str(document["_id"]): document for document in documents}


async def _active_membership(
    registry: TenantConnectionRegistry, identity_id: str
) -> dict[str, Any] | None:
    with run_as_system("platform: check the identity's active membership"):
        return await registry.database[USERS_COLLECTION].find_one(
            {"identity_id": identity_id, "status": "active", "deleted_at": None}
        )


def _object_id(value: str) -> ObjectId | None:
    return ObjectId(value) if ObjectId.is_valid(value) else None


def _person_name(name: PlatformName) -> PersonName:
    return PersonName(given=list(name.given), family=name.family)


def _tenant_out(tenant: Tenant, *, users: int, patients: int) -> PlatformTenantOut:
    return PlatformTenantOut(
        id=tenant.id or "",
        name=tenant.name,
        slug=tenant.slug,
        code=tenant.code,
        status=tenant.status,
        plan=tenant.plan,
        country=tenant.country,
        timezone=tenant.timezone,
        created_at=tenant.created_at,
        users=users,
        patients=patients,
    )


__all__ = [
    "DEFAULT_VISIT_TYPES",
    "create_staff",
    "get_tenant",
    "list_tenant_roles",
    "list_tenant_staff",
    "list_tenants",
    "login_platform_user",
    "provision_tenant",
    "remove_staff",
]

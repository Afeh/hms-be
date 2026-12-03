"""Platform administration realm: tenant and staff provisioning (plan §25)."""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient

from app.core import Settings
from app.core.security import AccessTokenClaims, encode_access_token, hash_password
from app.db import TenantConnectionRegistry
from app.db.identities import normalize_email
from app.db.indexes import create_indexes, create_platform_indexes
from app.main import create_app
from app.models.platform_user import PlatformUser

MONGODB_URI = os.environ.get("MONGODB_URI")
PASSWORD = "Password123!"

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        MONGODB_URI is None, reason="set MONGODB_URI to run platform integration tests"
    ),
]

PLATFORM_EMAIL = "superuser@platform.example"


async def _seed_platform_user(
    registry: TenantConnectionRegistry, email: str = PLATFORM_EMAIL
) -> PlatformUser:
    user = PlatformUser(
        email=email,
        email_normalized=normalize_email(email),
        name={"given": ["Ade"], "family": "Super"},
        password_hash=hash_password(PASSWORD),
        roles=["platform_admin"],
        status="active",
    )
    result = await registry.database["platform_users"].insert_one(
        user.model_dump(by_alias=True, exclude_none=True)
    )
    return user.model_copy(update={"id": str(result.inserted_id)})


@pytest.fixture
async def api() -> AsyncIterator[tuple[AsyncClient, TenantConnectionRegistry, Settings]]:
    database = f"hms_test_platform_{uuid.uuid4().hex[:8]}"
    connection = TenantConnectionRegistry(MONGODB_URI or "", database, timeout_ms=5000)
    await create_indexes(connection.database)
    await create_platform_indexes(connection.database)
    settings = Settings(
        mongodb_uri=MONGODB_URI or "",
        mongodb_database=database,
        mongodb_server_selection_timeout_ms=5000,
        redis_url="redis://127.0.0.1:1/0",
    )
    app = create_app(settings)
    try:
        async with (
            LifespanManager(app),
            AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
        ):
            yield client, connection, settings
    finally:
        await connection.client.drop_database(database)
        await connection.close()


async def _platform_token(client: AsyncClient, registry: TenantConnectionRegistry) -> str:
    await _seed_platform_user(registry)
    response = await client.post(
        "/api/v1/platform/auth/login",
        json={"email": PLATFORM_EMAIL, "password": PASSWORD},
    )
    assert response.status_code == 200, response.text
    return str(response.json()["data"]["access_token"])


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _tenant_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "name": "Shalom Annex",
        "slug": f"shalom-annex-{uuid.uuid4().hex[:6]}",
        "code": "SHA",
        "country": "NG",
        "timezone": "Africa/Lagos",
        "plan": "trial",
    }
    payload.update(overrides)
    return payload


async def test_platform_login_cannot_call_tenant_routes(
    api: tuple[AsyncClient, TenantConnectionRegistry, Settings],
) -> None:
    client, registry, _ = api
    token = await _platform_token(client, registry)

    me = await client.get("/api/v1/platform/auth/me", headers=_auth(token))
    assert me.status_code == 200
    assert me.json()["data"]["email"] == PLATFORM_EMAIL
    assert me.json()["data"]["roles"] == ["platform_admin"]

    tenant_route = await client.get("/api/v1/auth/me", headers=_auth(token))
    assert tenant_route.status_code == 401


async def test_tenant_token_cannot_call_platform_routes(
    api: tuple[AsyncClient, TenantConnectionRegistry, Settings],
) -> None:
    client, _, settings = api
    tenant_token, _ = encode_access_token(
        settings,
        AccessTokenClaims(
            identity_id=str(uuid.uuid4().hex),
            user_id=str(uuid.uuid4().hex),
            tenant_id=str(uuid.uuid4().hex),
            session_id=str(uuid.uuid4().hex),
            perm_version=1,
            mfa=False,
        ),
    )

    response = await client.get("/api/v1/platform/auth/me", headers=_auth(tenant_token))
    assert response.status_code == 401


async def test_create_tenant_provisions_config_roles_and_admin(
    api: tuple[AsyncClient, TenantConnectionRegistry, Settings],
) -> None:
    client, registry, _ = api
    token = await _platform_token(client, registry)
    admin_email = f"admin-{uuid.uuid4().hex[:6]}@shalom.example"
    payload = _tenant_payload(
        admin={
            "email": admin_email,
            "name": {"given": ["Tunde"], "family": "Bello"},
            "role_key": "hospital_admin",
            "password": PASSWORD,
        }
    )

    response = await client.post("/api/v1/platform/tenants", json=payload, headers=_auth(token))
    assert response.status_code == 201, response.text
    data = response.json()["data"]
    tenant_id = data["tenant"]["id"]
    assert data["tenant"]["slug"] == payload["slug"]
    assert data["tenant"]["users"] == 1
    assert data["admin"]["email"] == admin_email

    config = await registry.database["tenant_configs"].find_one({"tenant_id": tenant_id})
    assert config is not None
    assert config["patient_id_format"]["prefix"] == "SHA"
    assert {item["key"] for item in config["visit_types"]} == {
        "outpatient",
        "inpatient",
        "emergency",
    }

    roles = await registry.database["roles"].find({"tenant_id": tenant_id}).to_list(length=10)
    assert {role["key"] for role in roles} == {
        "hospital_admin",
        "medical_director",
        "doctor",
        "nurse",
        "records_clerk",
    }

    # The provisioned admin can sign in to the hospital realm with the same password.
    login = await client.post(
        "/api/v1/auth/login", json={"email": admin_email, "password": PASSWORD}
    )
    assert login.status_code == 200, login.text
    assert login.json()["data"]["user"]["tenant_id"] == tenant_id


async def test_create_staff_lists_members_and_rejects_duplicates(
    api: tuple[AsyncClient, TenantConnectionRegistry, Settings],
) -> None:
    client, registry, _ = api
    token = await _platform_token(client, registry)
    created = await client.post(
        "/api/v1/platform/tenants", json=_tenant_payload(), headers=_auth(token)
    )
    tenant_id = created.json()["data"]["tenant"]["id"]

    roles = await client.get(f"/api/v1/platform/tenants/{tenant_id}/roles", headers=_auth(token))
    assert roles.status_code == 200
    assert {role["key"] for role in roles.json()["data"]["roles"]} >= {"doctor", "nurse"}

    nurse_email = f"nurse-{uuid.uuid4().hex[:6]}@shalom.example"
    staff_body = {
        "email": nurse_email,
        "name": {"given": ["Grace"], "family": "Mensah"},
        "role_key": "nurse",
        "password": PASSWORD,
    }
    created_staff = await client.post(
        f"/api/v1/platform/tenants/{tenant_id}/staff",
        json=staff_body,
        headers=_auth(token),
    )
    assert created_staff.status_code == 201, created_staff.text
    assert created_staff.json()["data"]["staff"]["role_keys"] == ["nurse"]

    listing = await client.get(f"/api/v1/platform/tenants/{tenant_id}/staff", headers=_auth(token))
    assert listing.status_code == 200
    emails = {member["email"] for member in listing.json()["data"]["staff"]}
    assert nurse_email in emails

    duplicate = await client.post(
        f"/api/v1/platform/tenants/{tenant_id}/staff",
        json=staff_body,
        headers=_auth(token),
    )
    assert duplicate.status_code == 409

    unknown_role = await client.post(
        f"/api/v1/platform/tenants/{tenant_id}/staff",
        json={
            "email": f"other-{uuid.uuid4().hex[:6]}@shalom.example",
            "name": {"given": ["Ada"], "family": "Okafor"},
            "role_key": "pharmacist",
            "password": PASSWORD,
        },
        headers=_auth(token),
    )
    assert unknown_role.status_code == 422
    assert unknown_role.json()["data"]["code"] == "unknown_role"


async def test_duplicate_slug_is_rejected(
    api: tuple[AsyncClient, TenantConnectionRegistry, Settings],
) -> None:
    client, registry, _ = api
    token = await _platform_token(client, registry)
    payload = _tenant_payload()

    first = await client.post("/api/v1/platform/tenants", json=payload, headers=_auth(token))
    assert first.status_code == 201

    second = await client.post("/api/v1/platform/tenants", json=payload, headers=_auth(token))
    assert second.status_code == 409
    assert second.json()["data"]["code"] == "slug_taken"


async def test_provisioning_writes_platform_audit(
    api: tuple[AsyncClient, TenantConnectionRegistry, Settings],
) -> None:
    client, registry, _ = api
    token = await _platform_token(client, registry)
    await client.post("/api/v1/platform/tenants", json=_tenant_payload(), headers=_auth(token))

    actions = [
        document["action"] async for document in registry.database["platform_audit_logs"].find({})
    ]
    assert "platform.login" in actions
    assert "platform.tenant.create" in actions
    created = await registry.database["platform_audit_logs"].find_one(
        {"action": "platform.tenant.create"}
    )
    assert created is not None
    assert created["actor_email"] == PLATFORM_EMAIL
    assert created["created_at"] <= datetime.now(UTC)


async def test_remove_staff_revokes_access_and_hides_the_member(
    api: tuple[AsyncClient, TenantConnectionRegistry, Settings],
) -> None:
    client, registry, _ = api
    token = await _platform_token(client, registry)
    created = await client.post(
        "/api/v1/platform/tenants", json=_tenant_payload(), headers=_auth(token)
    )
    tenant_id = created.json()["data"]["tenant"]["id"]

    nurse_email = f"nurse-{uuid.uuid4().hex[:6]}@shalom.example"
    created_staff = await client.post(
        f"/api/v1/platform/tenants/{tenant_id}/staff",
        json={
            "email": nurse_email,
            "name": {"given": ["Grace"], "family": "Mensah"},
            "role_key": "nurse",
            "password": PASSWORD,
        },
        headers=_auth(token),
    )
    assert created_staff.status_code == 201, created_staff.text
    staff_id = created_staff.json()["data"]["staff"]["id"]

    login = await client.post(
        "/api/v1/auth/login", json={"email": nurse_email, "password": PASSWORD}
    )
    assert login.status_code == 200, login.text
    nurse_token = login.json()["data"]["access_token"]

    removed = await client.delete(
        f"/api/v1/platform/tenants/{tenant_id}/staff/{staff_id}", headers=_auth(token)
    )
    assert removed.status_code == 200, removed.text
    assert removed.json()["data"]["staff"]["status"] == "removed"

    listing = await client.get(f"/api/v1/platform/tenants/{tenant_id}/staff", headers=_auth(token))
    assert staff_id not in {member["id"] for member in listing.json()["data"]["staff"]}

    # The membership is gone, so the token minted before removal no longer resolves.
    stale = await client.get("/api/v1/auth/me", headers=_auth(nurse_token))
    assert stale.status_code == 401

    again = await client.post(
        "/api/v1/auth/login", json={"email": nurse_email, "password": PASSWORD}
    )
    assert again.status_code == 403
    assert again.json()["data"]["code"] == "account_deactivated"

    twice = await client.delete(
        f"/api/v1/platform/tenants/{tenant_id}/staff/{staff_id}", headers=_auth(token)
    )
    assert twice.status_code == 404

    audit = await registry.database["platform_audit_logs"].find_one(
        {"action": "platform.staff.remove"}
    )
    assert audit is not None
    assert audit["target_user_id"] == staff_id

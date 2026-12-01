"""Provision the first platform superuser and, by default, their hospital (plan §25).

By default, creates idempotently:

  - a ``platform_users`` record (the separate administration realm)
  - the hospital tenant plus its config and default role templates
  - the same person as the hospital's ``hospital_admin``, so they can sign in to
    the hospital app as well as the platform console

Pass ``--superuser-only`` to create only the platform user and provision tenants
later through the platform API.

Run from the backend directory:

    uv run python scripts/seed_platform.py --superuser-only --email admin@example.com

If omitted, the password is generated and printed once. It is never printed when
provided explicitly.
"""

from __future__ import annotations

import argparse
import asyncio
import secrets
import sys

from app.core.config import get_settings
from app.core.security import hash_password
from app.db import IdentityRepository, TenantConnectionRegistry, TenantStore
from app.db.identities import normalize_email
from app.db.indexes import ROLES_COLLECTION, USERS_COLLECTION
from app.db.platform_users import PlatformUserRepository
from app.models.identity import PersonName
from app.models.platform_user import PlatformUser
from app.models.tenant import Tenant
from app.schemas.platform import (
    PlatformName,
    PlatformStaffCreate,
    PlatformTenantCreate,
)
from app.services import platform as platform_service

DEFAULT_EMAIL = "balogunafebu22@gmail.com"
DEFAULT_GIVEN = "Afebu"
DEFAULT_FAMILY = "Balogun"
DEFAULT_TENANT_NAME = "Shalom Specialist Hospital"
DEFAULT_SLUG = "shalom-specialist-hospital"
DEFAULT_CODE = "SSH"


async def _main(args: argparse.Namespace) -> int:
    settings = get_settings()
    if settings.environment == "production" and not args.allow_production:
        print(
            "Refusing to seed with ENVIRONMENT=production; pass --allow-production to override.",
            file=sys.stderr,
        )
        return 1

    password: str = args.password or secrets.token_urlsafe(18)
    generated = args.password is None

    registry = TenantConnectionRegistry(
        settings.mongodb_uri,
        settings.mongodb_database,
        timeout_ms=settings.mongodb_server_selection_timeout_ms,
    )
    try:
        await registry.ping()
        print(f"Database: {settings.mongodb_database}")

        platform_user = await _ensure_platform_user(registry, args, password)
        if args.superuser_only:
            print("\n=== Platform superuser ready ===")
            print(f"  Name:            {' '.join(args.given)} {args.family}")
            print(f"  Email:           {args.email}")
            if generated:
                print(f"  Password:        {password}   (generated once — store it now)")
            print(f"  Platform roles:  {', '.join(platform_user.roles)}")
            print("  Console:         /console  (frontend, hidden route)")
            return 0

        tenant, created = await _ensure_tenant(registry, args, platform_user, password)
        await _ensure_membership(registry, tenant.id or "", platform_user, args, password)

        print("\n=== Platform superuser ready ===")
        print(f"  Name:            {' '.join(args.given)} {args.family}")
        print(f"  Email:           {args.email}")
        if generated:
            print(f"  Password:        {password}   (generated once — store it now)")
        print(f"  Platform roles:  {', '.join(platform_user.roles)}")
        print("  Console:         /console  (frontend, hidden route)")
        print("\n=== Hospital ===")
        print(f"  Name:            {tenant.name}")
        print(f"  Slug:            {tenant.slug}")
        print(f"  Tenant ID:       {tenant.id}")
        origin = "created now" if created else "already existed"
        print(f"  Status:          {tenant.status}  ({origin})")
        print(f"  Hospital admin:  {args.email} (hospital_admin)")
        return 0
    finally:
        await registry.close()


async def _ensure_platform_user(
    registry: TenantConnectionRegistry, args: argparse.Namespace, password: str
) -> PlatformUser:
    repository = PlatformUserRepository(registry)
    existing = await repository.find_by_email(normalize_email(args.email))
    name = PlatformName(given=args.given, family=args.family)

    if existing is not None and existing.id is not None:
        changes: dict[str, object] = {
            "name": PersonName(given=list(name.given), family=name.family).model_dump(),
            "roles": ["platform_admin"],
            "status": "active",
        }
        if args.password:
            changes["password_hash"] = hash_password(password)
        updated = await repository.update(existing.id, changes)
        print(f"Platform user already existed: {args.email} (details refreshed)")
        return updated or existing

    created = await repository.create(
        PlatformUser(
            email=args.email,
            email_normalized=normalize_email(args.email),
            name=PersonName(given=list(name.given), family=name.family),
            password_hash=hash_password(password),
            roles=["platform_admin"],
            status="active",
        )
    )
    print(f"Created platform user: {args.email}")
    return created


async def _ensure_tenant(
    registry: TenantConnectionRegistry,
    args: argparse.Namespace,
    actor: PlatformUser,
    password: str,
) -> tuple[Tenant, bool]:
    store = TenantStore(registry)
    existing = await store.get_by_slug(args.slug)
    if existing is not None:
        print(f"Hospital already existed: {existing.name} ({existing.slug})")
        return existing, False

    payload = PlatformTenantCreate(
        name=args.tenant_name,
        slug=args.slug,
        code=args.code,
        country=args.country,
        timezone=args.timezone,
        plan=args.plan,
        admin=PlatformStaffCreate(
            email=args.email,
            name=PlatformName(given=args.given, family=args.family),
            role_key="hospital_admin",
            password=password,
        ),
    )
    await platform_service.provision_tenant(registry, payload=payload, actor=actor)
    created = await store.get_by_slug(args.slug)
    if created is None:
        raise RuntimeError("the hospital was not created")
    print(f"Created hospital: {created.name} ({created.slug})")
    return created, True


async def _ensure_membership(
    registry: TenantConnectionRegistry,
    tenant_id: str,
    actor: PlatformUser,
    args: argparse.Namespace,
    password: str,
) -> None:
    """Make sure the superuser can also sign in to the hospital itself."""
    identity = await IdentityRepository(registry).find_by_email(normalize_email(args.email))
    if identity is not None and identity.id is not None:
        membership = await registry.database[USERS_COLLECTION].find_one(
            {"tenant_id": tenant_id, "identity_id": identity.id, "deleted_at": None}
        )
        if membership is not None:
            return

    admin_role = await registry.database[ROLES_COLLECTION].find_one(
        {"tenant_id": tenant_id, "key": "hospital_admin", "deleted_at": None}
    )
    if admin_role is None:
        print("WARNING: hospital_admin role is missing; staff account not created", file=sys.stderr)
        return

    await platform_service.create_staff(
        registry,
        tenant_id=tenant_id,
        payload=PlatformStaffCreate(
            email=args.email,
            name=PlatformName(given=args.given, family=args.family),
            role_key="hospital_admin",
            password=password,
        ),
        actor=actor,
    )
    print(f"Hospital membership created: {args.email} (hospital_admin)")


def main() -> int:
    parser = argparse.ArgumentParser(prog="seed_platform", description=__doc__)
    parser.add_argument("--email", default=DEFAULT_EMAIL)
    parser.add_argument("--given", nargs="+", default=[DEFAULT_GIVEN])
    parser.add_argument("--family", default=DEFAULT_FAMILY)
    parser.add_argument("--tenant-name", default=DEFAULT_TENANT_NAME)
    parser.add_argument("--slug", default=DEFAULT_SLUG)
    parser.add_argument("--code", default=DEFAULT_CODE)
    parser.add_argument("--country", default="NG")
    parser.add_argument("--timezone", default="Africa/Lagos")
    parser.add_argument("--plan", default="starter")
    parser.add_argument(
        "--password",
        default=None,
        help="initial password (min 12 chars). Omit to generate one and print it once.",
    )
    parser.add_argument(
        "--allow-production",
        action="store_true",
        help="permit seeding when ENVIRONMENT=production",
    )
    parser.add_argument(
        "--superuser-only",
        action="store_true",
        help="create only the platform superuser; add tenants through the platform API",
    )
    args = parser.parse_args()

    if args.password is not None and len(args.password) < 12:
        parser.error("--password must be at least 12 characters")

    return asyncio.run(_main(args))


if __name__ == "__main__":
    raise SystemExit(main())

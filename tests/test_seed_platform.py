from __future__ import annotations

from argparse import Namespace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import scripts.seed_platform as seed_platform


@pytest.mark.asyncio
async def test_superuser_only_does_not_provision_a_tenant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = SimpleNamespace(ping=AsyncMock(), close=AsyncMock())
    settings = SimpleNamespace(
        environment="local",
        mongodb_uri="mongodb://localhost",
        mongodb_database="test",
        mongodb_server_selection_timeout_ms=5000,
    )
    ensure_platform_user = AsyncMock(return_value=SimpleNamespace(roles=["platform_admin"]))
    ensure_tenant = AsyncMock()
    ensure_membership = AsyncMock()
    monkeypatch.setattr(seed_platform, "get_settings", lambda: settings)
    monkeypatch.setattr(seed_platform, "TenantConnectionRegistry", lambda *args, **kwargs: registry)
    monkeypatch.setattr(seed_platform, "_ensure_platform_user", ensure_platform_user)
    monkeypatch.setattr(seed_platform, "_ensure_tenant", ensure_tenant)
    monkeypatch.setattr(seed_platform, "_ensure_membership", ensure_membership)
    args = Namespace(
        allow_production=False,
        password="a-test-password-long-enough",
        superuser_only=True,
        given=["Test"],
        family="Admin",
        email="admin@example.com",
    )

    result = await seed_platform._main(args)

    assert result == 0
    ensure_platform_user.assert_awaited_once()
    ensure_tenant.assert_not_awaited()
    ensure_membership.assert_not_awaited()
    registry.close.assert_awaited_once()

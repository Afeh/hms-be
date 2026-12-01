"""Stored shape of a platform user (plan §6.2, §25).

``platform_users`` is the separate administration realm: it is exempt from the
tenant guard and never carries a ``tenant_id``. A platform user authenticates
against ``/platform/auth/login`` and can only call ``/platform`` routes.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.identity import MfaState, PersonName

PlatformRole = Literal["platform_admin", "platform_support"]
PlatformUserStatus = Literal["active", "disabled"]


def _default_roles() -> list[PlatformRole]:
    return ["platform_admin"]


class PlatformUser(BaseModel):
    """One member of the platform administration team."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    id: str | None = Field(default=None, alias="_id")
    email: str
    email_normalized: str
    name: PersonName
    password_hash: str | None = None
    roles: list[PlatformRole] = Field(default_factory=_default_roles)
    status: PlatformUserStatus = "active"
    failed_login_count: int = 0
    locked_until: datetime | None = None
    last_login_at: datetime | None = None
    mfa: MfaState = Field(default_factory=MfaState)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime | None = None

    @field_validator("id", mode="before")
    @classmethod
    def _id_to_str(cls, value: object) -> object:
        return str(value) if value is not None else None

    @property
    def is_active(self) -> bool:
        return self.status == "active"


__all__ = ["PlatformRole", "PlatformUser", "PlatformUserStatus"]

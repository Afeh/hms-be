"""Request and response shapes for the platform administration API (plan §25)."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

from app.schemas.base import BaseSchema

PlatformTenantPlan = Literal["trial", "starter", "professional", "enterprise", "standard"]


def _given_to_list(value: object) -> object:
    """Accept a single given name as well as a list."""
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    return value


class PlatformName(BaseModel):
    """A person's name in the platform API."""

    model_config = ConfigDict(extra="ignore")

    given: list[str] = Field(min_length=1)
    family: str = Field(min_length=1, max_length=120)

    _normalise_given = field_validator("given", mode="before")(_given_to_list)


class PlatformNameOut(BaseModel):
    """A person's name as returned by the platform API."""

    model_config = ConfigDict(extra="ignore")

    given: list[str]
    family: str


class PlatformLoginRequest(BaseSchema):
    """Credentials accepted by ``POST /platform/auth/login``."""

    email: EmailStr
    password: str = Field(min_length=1, max_length=128)


class PlatformUserOut(BaseModel):
    """The signed-in platform user."""

    model_config = ConfigDict(extra="ignore")

    id: str
    email: str
    name: PlatformNameOut
    roles: list[str]


class PlatformLoginResponse(BaseModel):
    """The successful platform login response payload."""

    model_config = ConfigDict(extra="ignore")

    access_token: str
    expires_in: int
    user: PlatformUserOut


class PlatformStaffCreate(BaseModel):
    """One staff member to provision inside a tenant."""

    model_config = ConfigDict(extra="ignore")

    email: EmailStr
    name: PlatformName
    role_key: str = Field(min_length=1, max_length=40)
    password: str = Field(min_length=12, max_length=128)
    phone: str | None = Field(default=None, max_length=30)
    display_name: str | None = Field(default=None, max_length=120)


class PlatformTenantCreate(BaseModel):
    """Everything needed to provision a hospital."""

    model_config = ConfigDict(extra="ignore")

    name: str = Field(min_length=2, max_length=120)
    slug: str = Field(min_length=2, max_length=40, pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
    code: str = Field(min_length=2, max_length=6, pattern=r"^[A-Z0-9]{2,6}$")
    country: str | None = Field(default=None, min_length=2, max_length=2)
    timezone: str = Field(default="UTC", min_length=1, max_length=64)
    plan: PlatformTenantPlan = "trial"
    admin: PlatformStaffCreate | None = None


class PlatformTenantOut(BaseModel):
    """A hospital and its coarse counts; never patient data."""

    model_config = ConfigDict(extra="ignore")

    id: str
    name: str
    slug: str
    code: str | None = None
    status: str
    plan: str
    country: str | None = None
    timezone: str
    created_at: datetime | None = None
    users: int = 0
    patients: int = 0


class PlatformTenantListResponse(BaseModel):
    """``GET /platform/tenants`` payload."""

    model_config = ConfigDict(extra="ignore")

    tenants: list[PlatformTenantOut]


class PlatformTenantCreateResponse(BaseModel):
    """``POST /platform/tenants`` payload."""

    model_config = ConfigDict(extra="ignore")

    tenant: PlatformTenantOut
    admin: PlatformStaffOut | None = None


class PlatformRoleOut(BaseModel):
    """A tenant role available when provisioning staff."""

    model_config = ConfigDict(extra="ignore")

    key: str
    name: str
    mfa_required: bool = False


class PlatformRoleListResponse(BaseModel):
    """``GET /platform/tenants/{id}/roles`` payload."""

    model_config = ConfigDict(extra="ignore")

    roles: list[PlatformRoleOut]


class PlatformStaffOut(BaseModel):
    """A provisioned tenant member."""

    model_config = ConfigDict(extra="ignore")

    id: str
    identity_id: str | None = None
    email: str
    name: PlatformNameOut
    role_keys: list[str] = Field(default_factory=list)
    status: str
    created_at: datetime | None = None


class PlatformStaffListResponse(BaseModel):
    """``GET /platform/tenants/{id}/staff`` payload."""

    model_config = ConfigDict(extra="ignore")

    staff: list[PlatformStaffOut]


__all__ = [
    "PlatformLoginRequest",
    "PlatformLoginResponse",
    "PlatformName",
    "PlatformNameOut",
    "PlatformRoleListResponse",
    "PlatformRoleOut",
    "PlatformStaffCreate",
    "PlatformStaffListResponse",
    "PlatformStaffOut",
    "PlatformTenantCreate",
    "PlatformTenantCreateResponse",
    "PlatformTenantListResponse",
    "PlatformTenantOut",
    "PlatformTenantPlan",
    "PlatformUserOut",
]

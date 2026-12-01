"""Access tokens for the platform administration realm (plan §5.1, §25).

Platform tokens are signed with the same secret but a different issuer, audience
and ``realm`` claim, so a platform token can never satisfy a tenant route and a
tenant token can never satisfy a platform route. That is the hard boundary the
plan requires: one code path cannot be talked into the other realm.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt

from app.core.config import Settings

PLATFORM_REALM = "platform"
PLATFORM_TOKEN_ALGORITHM = "HS256"  # noqa: S105 - an algorithm name, not a secret


class PlatformTokenError(Exception):
    """A platform token is missing, malformed, expired or from the wrong realm."""


@dataclass(frozen=True, slots=True)
class PlatformTokenClaims:
    """Identifiers carried by a platform access token."""

    platform_user_id: str
    roles: tuple[str, ...]


def encode_platform_token(settings: Settings, claims: PlatformTokenClaims) -> tuple[str, int]:
    """Sign a platform access token and return it with its lifetime in seconds."""
    now = datetime.now(UTC)
    expires_in = settings.platform_access_token_ttl_seconds
    payload: dict[str, Any] = {
        "sub": claims.platform_user_id,
        "roles": list(claims.roles),
        "realm": PLATFORM_REALM,
        "iss": settings.platform_jwt_issuer,
        "aud": settings.platform_jwt_audience,
        "iat": now,
        "exp": now + timedelta(seconds=expires_in),
    }
    token = jwt.encode(payload, settings.jwt_secret, algorithm=PLATFORM_TOKEN_ALGORITHM)
    return token, expires_in


def decode_platform_token(token: str, settings: Settings) -> PlatformTokenClaims:
    """Validate signature, realm, issuer, audience and expiry."""
    try:
        payload = jwt.decode(
            token,
            settings.jwt_secret,
            algorithms=[PLATFORM_TOKEN_ALGORITHM],
            audience=settings.platform_jwt_audience,
            issuer=settings.platform_jwt_issuer,
            options={"require": ["exp", "iat", "iss", "aud", "sub", "realm", "roles"]},
        )
    except jwt.InvalidTokenError as exc:
        raise PlatformTokenError(str(exc)) from exc

    if payload.get("realm") != PLATFORM_REALM:
        raise PlatformTokenError("token is not a platform token")
    subject = payload.get("sub")
    roles = payload.get("roles")
    if not isinstance(subject, str) or not subject:
        raise PlatformTokenError("token subject is malformed")
    if not isinstance(roles, list) or not all(isinstance(role, str) for role in roles):
        raise PlatformTokenError("token roles are malformed")
    return PlatformTokenClaims(platform_user_id=subject, roles=tuple(roles))


__all__ = [
    "PLATFORM_REALM",
    "PlatformTokenClaims",
    "PlatformTokenError",
    "decode_platform_token",
    "encode_platform_token",
]

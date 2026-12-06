"""Who is calling: Keycloak access tokens (OIDC), verified locally against the realm's signing keys.

Identity always comes from a verified token, never from a request body: an approval records the
`sub` and role the token proves. Roles are Keycloak realm roles, filtered to the four we know.
What each role may do is a Cedar decision (policies/humans.cedar), not an `if` here.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import jwt

from navigator.gateway.policy import HUMAN_ROLES

# Who signs on approval records, when a person holds more than one approving role.
APPROVER_ROLE_ORDER = ("clinician", "pa_coordinator")


class AuthError(Exception):
    pass


@dataclass(frozen=True)
class User:
    sub: str
    username: str
    roles: tuple[str, ...]
    name: str = ""

    @property
    def principal(self) -> str:
        return f"user:{self.username}"

    @property
    def approver_role(self) -> str | None:
        return next((r for r in APPROVER_ROLE_ORDER if r in self.roles), None)

    def to_session(self) -> dict[str, Any]:
        return {"sub": self.sub, "username": self.username, "roles": list(self.roles), "name": self.name}

    @classmethod
    def from_session(cls, d: dict[str, Any]) -> User:
        return cls(d["sub"], d["username"], tuple(d["roles"]), d.get("name", ""))


def user_from_claims(claims: dict[str, Any]) -> User:
    roles = tuple(r for r in (claims.get("realm_access") or {}).get("roles", []) if r in HUMAN_ROLES)
    username = claims.get("preferred_username") or claims["sub"]
    return User(sub=claims["sub"], username=username, roles=roles, name=claims.get("name", ""))


class TokenVerifier:
    """RS256 only; issuer, audience, expiry and subject are required. Keys come from the realm's JWKS
    endpoint (cached by PyJWKClient) or, in tests, from a resolver."""

    def __init__(self, issuer: str, audience: str,
                 key_for: Callable[[str], Any] | None = None, leeway_seconds: int = 30,
                 internal_url: str | None = None) -> None:
        self.issuer, self.audience, self.leeway = issuer, audience, leeway_seconds
        if key_for is None:
            base = (internal_url or issuer).rstrip("/")
            client = jwt.PyJWKClient(f"{base}/protocol/openid-connect/certs", cache_keys=True, lifespan=600)
            key_for = lambda token: client.get_signing_key_from_jwt(token).key  # noqa: E731
        self.key_for = key_for

    def claims(self, token: str) -> dict[str, Any]:
        try:
            key = self.key_for(token)
            return jwt.decode(token, key, algorithms=["RS256"], audience=self.audience, issuer=self.issuer,
                              leeway=self.leeway, options={"require": ["exp", "iat", "iss", "aud", "sub"]})
        except jwt.PyJWKClientError as e:
            raise AuthError(f"signing keys unavailable: {e}") from e
        except jwt.InvalidTokenError as e:
            raise AuthError(f"invalid token: {e}") from e

    def verify(self, token: str) -> User:
        return user_from_claims(self.claims(token))

"""Access tokens for tests, signed with a throwaway RSA key (no Keycloak needed)."""
from __future__ import annotations

import time
import uuid
from typing import Any

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

from navigator.auth import TokenVerifier

ISSUER = "http://localhost:8180/realms/pa-navigator"
AUDIENCE = "pa-navigator"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
SUBS = {name: str(uuid.uuid5(uuid.NAMESPACE_URL, name)) for name in
        ("dr.lee", "pat.coord", "ada.admin", "audrey.audit", "sam.norole", "mallory")}


def verifier() -> TokenVerifier:
    return TokenVerifier(ISSUER, AUDIENCE, key_for=lambda _t: KEY.public_key())


def token(username: str, *roles: str, key: Any = None, **over: Any) -> str:
    now = int(time.time())
    claims = {"iss": ISSUER, "aud": [AUDIENCE, "account"], "sub": SUBS.get(username, username), "iat": now,
              "exp": now + 600, "preferred_username": username, "name": username.title(),
              "realm_access": {"roles": list(roles) + ["offline_access"]}, **over}
    return jwt.encode(claims, key or KEY, algorithm="RS256", headers={"kid": "test"})


def bearer(username: str, *roles: str, **over: Any) -> dict[str, str]:
    return {"Authorization": f"Bearer {token(username, *roles, **over)}"}


CLINICIAN = ("dr.lee", "clinician")
COORDINATOR = ("pat.coord", "pa_coordinator")
ADMIN = ("ada.admin", "admin")
AUDITOR = ("audrey.audit", "auditor")

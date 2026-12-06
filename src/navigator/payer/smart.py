"""SMART Backend Services: how the Commit Service authenticates to a payer (asymmetric client credentials).

No shared secret leaves this machine. We hold a private key; the payer has our public keys (a JWKS,
registered once). For each access token we sign a short-lived JWT ("client assertion") naming us as
issuer and the payer's token endpoint as audience, and exchange it for a bearer token
(https://hl7.org/fhir/smart-app-launch/backend-services.html). Only the process that submits holds the
key (ADR 0003): the case worker, which runs the models, cannot reach it.

The token endpoint comes from the payer's `.well-known/smart-configuration`. Tokens are cached until
shortly before they expire; a 401 drops the cached token and retries once with a fresh one.
"""
from __future__ import annotations

import json
import threading
import time
import uuid
from collections.abc import Callable, Generator
from pathlib import Path
from typing import Any

import httpx
import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from navigator.errors import PermanentError, TransientError

ASSERTION_TYPE = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"
ALG = "ES384"  # SMART requires servers to support ES384 and RS384


def new_key() -> ec.EllipticCurvePrivateKey:
    return ec.generate_private_key(ec.SECP384R1())


def private_pem(key: ec.EllipticCurvePrivateKey) -> bytes:
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption())


def public_jwks(key: ec.EllipticCurvePrivateKey, kid: str) -> dict[str, Any]:
    """The JWKS the payer registers: public half only, marked for signature verification."""
    jwk = json.loads(jwt.algorithms.ECAlgorithm.to_jwk(key.public_key()))
    return {"keys": [{**jwk, "kid": kid, "alg": ALG, "use": "sig", "key_ops": ["verify"]}]}


def load_key(path: Path) -> tuple[ec.EllipticCurvePrivateKey, str]:
    """The private key and its kid (stored alongside as <name>.kid)."""
    key = serialization.load_pem_private_key(path.read_bytes(), password=None)
    if not isinstance(key, ec.EllipticCurvePrivateKey):
        raise PermanentError(f"{path}: expected an EC private key for {ALG}")
    return key, path.with_suffix(".kid").read_text().strip()


class SmartBackendAuth(httpx.Auth):
    def __init__(self, fhir_base: str, client_id: str, key: ec.EllipticCurvePrivateKey, kid: str,
                 scope: str, *, token_url: str | None = None, clock: Callable[[], float] = time.time) -> None:
        self.fhir_base, self.client_id, self.key, self.kid = fhir_base.rstrip("/"), client_id, key, kid
        self.scope, self.token_url, self.clock = scope, token_url, clock
        self._token: str | None = None
        self._expires = 0.0
        self._lock = threading.Lock()

    def assertion(self, audience: str) -> str:
        now = int(self.clock())
        claims = {"iss": self.client_id, "sub": self.client_id, "aud": audience,
                  "exp": now + 300, "iat": now, "jti": str(uuid.uuid4())}
        return jwt.encode(claims, self.key, algorithm=ALG, headers={"kid": self.kid, "typ": "JWT"})

    def auth_flow(self, request: httpx.Request) -> Generator[httpx.Request, httpx.Response, None]:
        if self.token_url is None:
            resp = yield httpx.Request("GET", f"{self.fhir_base}/.well-known/smart-configuration",
                                       headers={"Accept": "application/json"})
            resp.read()
            self.token_url = self._token_endpoint(resp)
        for attempt in range(2):
            with self._lock:
                fresh = self._token is not None and self.clock() < self._expires
            if not fresh:
                resp = yield httpx.Request("POST", self.token_url, data={
                    "grant_type": "client_credentials", "scope": self.scope,
                    "client_assertion_type": ASSERTION_TYPE, "client_assertion": self.assertion(self.token_url)},
                    headers={"Accept": "application/json"})
                resp.read()
                self._store(resp)
            request.headers["Authorization"] = f"Bearer {self._token}"
            response = yield request
            if response.status_code != 401 or attempt:
                return
            with self._lock:  # the payer no longer accepts this token: fetch a new one once
                self._token = None

    @staticmethod
    def _token_endpoint(resp: httpx.Response) -> str:
        if resp.status_code >= 500:
            raise TransientError(f"smart-configuration -> {resp.status_code}")
        try:
            url = resp.json()["token_endpoint"]
        except (ValueError, KeyError, TypeError) as e:
            raise PermanentError(f"payer smart-configuration has no token_endpoint ({resp.status_code})") from e
        return str(url)

    def _store(self, resp: httpx.Response) -> None:
        if resp.status_code == 429 or resp.status_code >= 500:
            raise TransientError(f"token endpoint -> {resp.status_code}")
        if resp.status_code >= 400:
            # A refused assertion is configuration (wrong client id, key not registered): no retry helps.
            raise PermanentError(f"token endpoint refused our client assertion -> {resp.status_code}: "
                                 f"{resp.text[:300]}", resp.status_code)
        body = resp.json()
        with self._lock:
            self._token = body["access_token"]
            self._expires = self.clock() + max(0, int(body.get("expires_in", 300)) - 30)

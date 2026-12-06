"""SMART Backend Services client authentication (payer/smart.py), against a scripted token server."""
from __future__ import annotations

from typing import Any
from urllib.parse import parse_qs

import httpx
import jwt
import pytest

from navigator.errors import PermanentError
from navigator.payer.http import PayerHttp
from navigator.payer.smart import ASSERTION_TYPE, SmartBackendAuth, new_key, public_jwks

BASE = "https://payer.test"
TOKEN_URL = "https://auth.payer.test/token"  # noqa: S105 - a URL, not a secret


class Server:
    def __init__(self, *, refuse: bool = False, reject_first_token: bool = False) -> None:
        self.refuse, self.reject_first_token = refuse, reject_first_token
        self.assertions: list[dict[str, Any]] = []
        self.token_calls = self.config_calls = 0
        self.auth_headers: list[str | None] = []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        if req.url.path == "/fhir/.well-known/smart-configuration":
            self.config_calls += 1
            return httpx.Response(200, json={"token_endpoint": TOKEN_URL})
        if str(req.url) == TOKEN_URL:
            self.token_calls += 1
            form = {k: v[0] for k, v in parse_qs(req.content.decode()).items()}
            self.assertions.append(form)
            if self.refuse:
                return httpx.Response(401, json={"error": "invalid_client"})
            return httpx.Response(200, json={"access_token": f"tok-{self.token_calls}", "expires_in": 300})
        self.auth_headers.append(req.headers.get("Authorization"))
        if self.reject_first_token and req.headers.get("Authorization") == "Bearer tok-1":
            return httpx.Response(401)
        return httpx.Response(200, json={"resourceType": "Bundle", "entry": []})


def client(server: Server, now: list[float]) -> tuple[PayerHttp, Any]:
    key = new_key()
    auth = SmartBackendAuth(f"{BASE}/fhir", "pa-navigator", key, "k1", "system/Claim.c", clock=lambda: now[0])
    return PayerHttp(BASE, transport=httpx.MockTransport(server), auth=auth), key


def test_token_request_carries_a_signed_assertion_the_payer_can_verify() -> None:
    server, now = Server(), [1_000_000.0]
    http, key = client(server, now)
    http.post_json("/fhir/Claim/$submit", {"resourceType": "Bundle"}, retry=False)
    [form] = server.assertions
    assert form["grant_type"] == "client_credentials" and form["client_assertion_type"] == ASSERTION_TYPE
    assert form["scope"] == "system/Claim.c"
    jwk = jwt.PyJWK(public_jwks(key, "k1")["keys"][0])  # what the payer registered
    claims = jwt.decode(form["client_assertion"], jwk, algorithms=["ES384"], audience=TOKEN_URL,
                        options={"verify_exp": False})
    assert claims["iss"] == claims["sub"] == "pa-navigator" and claims["exp"] - claims["iat"] == 300
    assert jwt.get_unverified_header(form["client_assertion"])["kid"] == "k1"
    assert server.auth_headers == ["Bearer tok-1"]


def test_public_jwks_holds_no_private_key() -> None:
    [k] = public_jwks(new_key(), "k1")["keys"]
    assert "d" not in k and k["kty"] == "EC" and k["crv"] == "P-384"


def test_token_is_cached_until_it_nearly_expires() -> None:
    server, now = Server(), [1_000_000.0]
    http, _ = client(server, now)
    for _ in range(3):
        http.post_json("/fhir/Claim/$submit", {}, retry=False)
    assert server.token_calls == 1 and server.config_calls == 1
    now[0] += 271  # expires_in 300, refreshed 30 s early
    http.post_json("/fhir/Claim/$submit", {}, retry=False)
    assert server.token_calls == 2 and server.auth_headers[-1] == "Bearer tok-2"


def test_a_401_fetches_a_fresh_token_once() -> None:
    server, now = Server(reject_first_token=True), [1_000_000.0]
    http, _ = client(server, now)
    http.post_json("/fhir/Claim/$submit", {}, retry=False)
    assert server.auth_headers == ["Bearer tok-1", "Bearer tok-2"]


def test_a_refused_assertion_is_permanent() -> None:
    http, _ = client(Server(refuse=True), [1_000_000.0])
    with pytest.raises(PermanentError, match="refused our client assertion"):
        http.post_json("/fhir/Claim/$submit", {}, retry=False)

"""DEV ONLY: log in as a synthetic test user from infra/keycloak/pa-navigator-realm.json (generated per
machine by scripts/keycloak_realm.py; never committed).

Uses the `pa-dev-cli` client's password grant, so scripts can act as a person without a browser.
The realm file is the seed for these test users; a real deployment deletes that client.
"""
from __future__ import annotations

import json
from pathlib import Path

import httpx

REALM = Path(__file__).resolve().parents[1] / "infra/keycloak/pa-navigator-realm.json"


def password_of(username: str) -> str:
    users = {u["username"]: u for u in json.loads(REALM.read_text())["users"]}
    return str(users[username]["credentials"][0]["value"])


def dev_token(username: str, issuer: str = "http://localhost:8180/realms/pa-navigator") -> str:
    r = httpx.post(f"{issuer}/protocol/openid-connect/token", timeout=15, data={
        "grant_type": "password", "client_id": "pa-dev-cli", "username": username,
        "password": password_of(username), "scope": "openid"})
    r.raise_for_status()
    return str(r.json()["access_token"])


def bearer(username: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {dev_token(username)}"}

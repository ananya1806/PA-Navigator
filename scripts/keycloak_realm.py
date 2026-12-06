"""Make this machine's Keycloak realm from the committed template, with fresh random credentials.

The template (infra/keycloak/realm.template.json) holds placeholders, never credentials. This script
writes infra/keycloak/pa-navigator-realm.json (git-ignored, owner-only) with a random password per
synthetic test user and a random console client secret, and puts that secret into .env as
NAV_OIDC_CLIENT_SECRET (creating .env from .env.example if needed). Idempotent: an existing realm file
is kept, so the passwords don't change under a running Keycloak. CONSOLE_BASE_URL (default
http://localhost:8000) sets where Keycloak may send the browser back after login: the hosted demo and
Codespaces pass their public https address. Given for an existing realm file, it updates only those
addresses.

Usage: uv run python scripts/keycloak_realm.py      (make up-auth runs it)
"""
from __future__ import annotations

import json
import os
import re
import secrets
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "infra/keycloak/realm.template.json"
REALM = ROOT / "infra/keycloak/pa-navigator-realm.json"
ENV, ENV_EXAMPLE = ROOT / ".env", ROOT / ".env.example"


def secret() -> str:
    return "dev-" + secrets.token_urlsafe(18)


def set_env(lines: list[str], key: str, value: str, overwrite: bool) -> list[str]:
    for i, line in enumerate(lines):
        if line.startswith(f"{key}="):
            if overwrite or "<" in line or line.strip() == f"{key}=":
                lines[i] = f"{key}={value}"
            return lines
    return [*lines, f"{key}={value}"]


def set_console_base(realm: dict, base: str) -> bool:  # type: ignore[type-arg]
    """Point the console client's redirect, origin and logout addresses at `base`. True if changed."""
    base = base.rstrip("/")
    client = next(c for c in realm["clients"] if c["clientId"] == "pa-console")
    want = {"redirectUris": [f"{base}/console/callback"], "webOrigins": [base]}
    changed = any(client.get(k) != v for k, v in want.items()) or \
        client.get("attributes", {}).get("post.logout.redirect.uris") != f"{base}/console"
    client.update(want)
    client.setdefault("attributes", {})["post.logout.redirect.uris"] = f"{base}/console"
    return changed


def main() -> None:
    if REALM.exists():
        realm = json.loads(REALM.read_text())
        print(f"keeping {REALM.relative_to(ROOT)} (delete it to rotate the credentials)")
        if os.environ.get("CONSOLE_BASE_URL") and set_console_base(realm, os.environ["CONSOLE_BASE_URL"]):
            REALM.write_text(json.dumps(realm, indent=2) + "\n")
            os.chmod(REALM, 0o600)
            print(f"  console address set to {os.environ['CONSOLE_BASE_URL'].rstrip('/')}")
    else:
        base = os.environ.get("CONSOLE_BASE_URL", "http://localhost:8000").rstrip("/")
        text = TEMPLATE.read_text().replace("${CONSOLE_CLIENT_SECRET}", secret()).replace("${CONSOLE_BASE_URL}", base)
        text = re.sub(r"\$\{PASSWORD:[^}]+\}", lambda _m: secret(), text)
        realm = json.loads(text)
        REALM.write_text(json.dumps(realm, indent=2) + "\n")
        os.chmod(REALM, 0o600)
        print(f"wrote {REALM.relative_to(ROOT)} with new random credentials")
    client_secret = next(c["secret"] for c in realm["clients"] if c["clientId"] == "pa-console")

    if not ENV.exists():
        ENV.write_text(ENV_EXAMPLE.read_text())
        os.chmod(ENV, 0o600)
        print("created .env from .env.example")
    lines = ENV.read_text().splitlines()
    lines = set_env(lines, "NAV_OIDC_CLIENT_SECRET", client_secret, overwrite=True)
    lines = set_env(lines, "NAV_CONSOLE_SESSION_SECRET", secrets.token_urlsafe(32), overwrite=False)
    lines = set_env(lines, "NAV_WEBHOOK_SECRET", secrets.token_urlsafe(24), overwrite=False)
    ENV.write_text("\n".join(lines) + "\n")
    print("\nsynthetic test users (passwords are in the realm file above, readable only by you):")
    for u in realm["users"]:
        print(f"  {u['username']:14s} {', '.join(u.get('realmRoles', [])) or 'no role'}")
    sys.exit(0)


if __name__ == "__main__":
    main()

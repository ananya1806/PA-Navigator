# Keycloak realm (local development only)

`realm.template.json` is the committed realm: roles, clients and synthetic users, with **placeholders
instead of credentials**. `make up-auth` runs `scripts/keycloak_realm.py`, which writes this machine's
`pa-navigator-realm.json` (git-ignored, owner-only) with a random password per user and a random
console client secret, and puts that secret into `.env` as `NAV_OIDC_CLIENT_SECRET`. Keycloak imports
the generated file at start. Delete it and rerun `make up-auth` to rotate everything.

- Realm roles: `clinician`, `pa_coordinator` (may approve), `admin` (autonomy mode only), `auditor` (read-only).
- One synthetic user per role (`dr.lee`, `pat.coord`, `ada.admin`, `audrey.audit`), plus `sam.norole`
  with no role (for negative tests). Passwords: in your generated realm file.
- `pa-console`: confidential client, authorization code + PKCE (S256), redirect to
  `http://localhost:8000/console/callback`.
- `pa-dev-cli`: **dev only.** A public client with the password grant, used by the exit-check scripts
  to log in as each test user without a browser. A real deployment deletes it.
- Access tokens carry `aud: pa-navigator` and the realm roles; they live 15 minutes.

The port is published on `127.0.0.1:8180` only. The issuer the API trusts is
`http://localhost:8180/realms/pa-navigator`.

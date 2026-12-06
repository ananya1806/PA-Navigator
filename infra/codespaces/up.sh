#!/usr/bin/env bash
# Start the demo inside a GitHub Codespace (.devcontainer/devcontainer.json runs this on every start).
# Idempotent: a restarted codespace keeps its credentials and data.
set -euo pipefail
cd "$(dirname "$0")/../.."
: "${PUBLIC:=${DEMO_PUBLIC_URL:-}}"   # set DEMO_PUBLIC_URL to try this outside a codespace
if [ -z "$PUBLIC" ]; then
  : "${CODESPACE_NAME:?not in a GitHub Codespace (use make demo-lite locally)}"
  : "${GITHUB_CODESPACES_PORT_FORWARDING_DOMAIN:?not in a GitHub Codespace}"
  PUBLIC="https://${CODESPACE_NAME}-8088.${GITHUB_CODESPACES_PORT_FORWARDING_DOMAIN}"
fi
COMPOSE=(docker compose -f docker-compose.yml -f docker-compose.codespaces.yml --profile demo)

echo "waiting for Docker..."
for _ in $(seq 1 60); do docker info >/dev/null 2>&1 && break; sleep 2; done
docker info >/dev/null

touch .env && chmod 600 .env
grep -v '^DEMO_PUBLIC_URL=' .env > .env.tmp || true
printf 'DEMO_PUBLIC_URL=%s\n' "$PUBLIC" >> .env.tmp && mv .env.tmp .env && chmod 600 .env

"${COMPOSE[@]}" build navigator-api
"${COMPOSE[@]}" run --rm --no-deps --user "$(id -u):$(id -g)" -v "$PWD:/repo" -w /repo \
  -e CONSOLE_BASE_URL="$PUBLIC" --entrypoint python demo-setup scripts/keycloak_realm.py
"${COMPOSE[@]}" up -d
"${COMPOSE[@]}" run --rm demo-setup

echo
echo "PA Navigator is running: $PUBLIC/console"
echo "Sign in as dr.lee (clinician). This codespace's synthetic users and their passwords:"
"${COMPOSE[@]}" run --rm --no-deps --user "$(id -u):$(id -g)" -v "$PWD:/repo" -w /repo --entrypoint python \
  demo-setup -c 'import json
for u in json.load(open("infra/keycloak/pa-navigator-realm.json"))["users"]:
    print("  %-14s %s" % (u["username"], u["credentials"][0]["value"]))' 
echo "The port is private (only you, signed in to GitHub). To show someone else, Ports tab -> 8088 ->"
echo "right-click -> Port Visibility -> Public, and share the address with them."

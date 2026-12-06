#!/usr/bin/env bash
# Runs ON the VM (scripts/deploy_oracle.sh calls it): start the hosted demo behind Caddy.
# Usage: DEMO_HOST=<name> infra/oracle-vm/up.sh
set -euo pipefail
cd "$(dirname "$0")/../.."
: "${DEMO_HOST:?set DEMO_HOST, e.g. 129-146-1-2.sslip.io}"
COMPOSE=(docker compose -f docker-compose.yml -f docker-compose.oracle.yml --profile demo)
CREDS=.demo-credentials   # git-ignored; the basic-auth password, readable only by you

touch .env && chmod 600 .env
if [ ! -f "$CREDS" ]; then
  umask 077
  printf 'user=demo\npassword=%s\n' "$(head -c 18 /dev/urandom | base64 | tr -d '/+=' )" > "$CREDS"
fi
PASSWORD="$(sed -n 's/^password=//p' "$CREDS")"
HASH="$(docker run --rm caddy:2 caddy hash-password --plaintext "$PASSWORD")"

# Compose reads .env for ${...} in the compose files; a literal $ in a value is written as $$.
set_env() { grep -v "^$1=" .env > .env.tmp || true; printf '%s=%s\n' "$1" "$2" >> .env.tmp; mv .env.tmp .env; chmod 600 .env; }
set_env DEMO_HOST "$DEMO_HOST"
set_env DEMO_USER demo
set_env DEMO_PASSWORD_HASH "${HASH//\$/\$\$}"

"${COMPOSE[@]}" build navigator-api
"${COMPOSE[@]}" run --rm --no-deps --user "$(id -u):$(id -g)" -v "$PWD:/repo" -w /repo \
  -e CONSOLE_BASE_URL="https://$DEMO_HOST" --entrypoint python demo-setup scripts/keycloak_realm.py
"${COMPOSE[@]}" up -d
"${COMPOSE[@]}" run --rm demo-setup

echo
echo "Hosted demo: https://$DEMO_HOST/console"
echo "Basic auth: user 'demo', password in ~/pa-navigator/$CREDS on the VM"
echo "Console users and passwords: ~/pa-navigator/infra/keycloak/pa-navigator-realm.json on the VM"

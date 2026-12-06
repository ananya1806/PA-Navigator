#!/usr/bin/env bash
# Deploy the hosted demo to an Oracle Cloud VM prepared with infra/oracle-vm/cloud-init.yaml.
# Copies the project over SSH (exactly the files git would publish: never .env, credentials, caches or
# data), then starts it on the VM behind Caddy (HTTPS + basic auth). Re-run to update.
#
# Usage: make deploy-oracle VM=ubuntu@<public-ip>      [DEMO_HOST=<dns name>; default <ip>.sslip.io]
set -euo pipefail
cd "$(dirname "$0")/.."
VM="${1:?usage: scripts/deploy_oracle.sh ubuntu@<public-ip>}"
IP="${VM#*@}"
DEMO_HOST="${DEMO_HOST:-${IP//./-}.sslip.io}"   # free DNS that resolves to the IP, so Caddy can get a certificate

echo "copying the project to $VM ..."
git ls-files --cached --others --exclude-standard -z \
  | rsync -az --from0 --files-from=- --relative ./ "$VM:pa-navigator/"
echo "starting the demo on the VM (the first run builds and loads for 5-10 minutes) ..."
ssh "$VM" "cd pa-navigator && chmod +x infra/oracle-vm/up.sh && DEMO_HOST=$DEMO_HOST infra/oracle-vm/up.sh"

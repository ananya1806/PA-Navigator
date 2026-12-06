# Hosted demo on an Oracle Cloud VM (Always Free)

The same stack as `make demo-lite`, on a free arm64 VM, reachable at an HTTPS address behind a
password. Synthetic data only; the console carries a banner saying so.

## 1. Create the VM (once)

1. Sign up for Oracle Cloud's Free Tier (it asks for a card to verify identity; Always Free resources
   are not charged).
2. **Compute → Instances → Create instance**
   - Image: **Canonical Ubuntu 24.04**. Shape: **VM.Standard.A1.Flex**, 4 OCPUs, 24 GB (the Always
     Free maximum; 2 OCPUs / 12 GB also works).
   - Networking: a public subnet with a public IPv4 address.
   - SSH keys: upload your public key (`~/.ssh/id_ed25519.pub`).
   - **Show advanced options → Management → Initialization script**: paste
     [`cloud-init.yaml`](cloud-init.yaml). It installs Docker and opens ports 80/443 on the VM.
3. **Networking → your VCN → the subnet's security list → Add ingress rules**: TCP 80 and TCP 443 from
   `0.0.0.0/0` (needed for the HTTPS certificate and the browser).
4. Wait a few minutes after it boots for cloud-init to finish (`ssh ubuntu@<ip> docker ps` works).

## 2. Deploy (and to update)

From the project folder on your Mac:

```bash
make deploy-oracle VM=ubuntu@<public-ip>
```

It copies exactly the files git would publish (never `.env` or credentials), builds the Navigator on
the VM, starts everything behind Caddy, loads the synthetic patients and signs the six demo orders.
At the end it prints the address: `https://<ip-with-dashes>.sslip.io/console`. sslip.io is a free DNS
name that resolves to the IP, so Caddy can get a Let's Encrypt certificate without you buying a
domain; pass `DEMO_HOST=demo.example.org` to use your own.

## Credentials

- **Basic auth** (in front of everything): user `demo`, password generated on the VM in
  `~/pa-navigator/.demo-credentials`.
- **Console users** (`dr.lee`, `audrey.audit`, ...): generated on the VM in
  `~/pa-navigator/infra/keycloak/pa-navigator-realm.json`.

Read them with `ssh ubuntu@<ip> cat pa-navigator/.demo-credentials`. Share them only with the people you
show the demo to.

## What's exposed

Only Caddy (80/443). Postgres, the EHR, the payer, the CQL engine and Keycloak's admin are reachable
only on the VM's private Docker network. The demo uses the rule-based stand-in model; no API key goes
to the VM.

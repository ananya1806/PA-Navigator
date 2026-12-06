# Hosted demo on an Oracle Cloud VM (Always Free)

The same stack as `make demo-lite`, on a free arm64 VM, reachable at an HTTPS address behind a
password. Synthetic data only; the console carries a banner saying so.

## 1. Create the VM (once)

1. Sign up for Oracle Cloud's Free Tier at <https://www.oracle.com/cloud/free/> (it asks for a card to
   verify identity; Always Free resources are not charged). The **home region** you pick is where
   Always Free compute must live, so choose one near you.
2. **Compute → Instances → Create instance**
   - Image: **Canonical Ubuntu 24.04**. Shape: **VM.Standard.A1.Flex**, **2 OCPUs, 12 GB**: the Always
     Free allowance since mid-2026 (1,500 OCPU-hours and 9,000 GB-hours a month; it was 4 / 24 before).
     Going over it gets free-only accounts' Arm instances shut down, so don't size it larger. The stack
     uses about 2.8 GB. If creation fails with "out of capacity", retry later or pick another
     availability domain.
   - Networking: a public subnet with a public IPv4 address.
   - SSH keys: upload your public key (for example `~/.ssh/id_rsa.pub`).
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

## Staying alive

Oracle may reclaim an Always Free instance that is idle for 7 days: 95th-percentile CPU, network and
(on Arm) memory all under 20%. The running stack uses about 2.8 GB, roughly 23% of 12 GB: just over
the line, so don't count on it. Oracle emails before it acts. If the VM is reclaimed, create a new one
and run `make deploy-oracle` again: the demo holds nothing that isn't rebuilt from the repo.
(<https://docs.oracle.com/en-us/iaas/Content/FreeTier/resourceref.htm>)

## What's exposed

Only Caddy (80/443). Postgres, the EHR, the payer, the CQL engine and Keycloak's admin are reachable
only on the VM's private Docker network. The demo uses the rule-based stand-in model; no API key goes
to the VM.

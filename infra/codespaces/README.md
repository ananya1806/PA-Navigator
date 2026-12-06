# The demo in a GitHub Codespace

The same stack as `make demo-lite`, in a cloud machine GitHub runs for you: no Docker, VM or card.

## Start it

Click **Open in GitHub Codespaces** in the main README (or **Code → Codespaces → Create codespace on
main** on GitHub). `.devcontainer/devcontainer.json` asks for a machine with at least 2 cores and 8 GB
and adds Docker; on every start it runs [`up.sh`](up.sh), which:

1. works out the codespace's public address, `https://<codespace>-8088.app.github.dev`;
2. builds the Navigator image and generates this codespace's synthetic users and passwords;
3. starts everything, with [Caddy](Caddyfile) putting Keycloak's login pages and the console behind
   port 8088 (GitHub's port forwarding provides the HTTPS);
4. loads the synthetic patients and signs the six demo orders;
5. prints the console address and the users' passwords.

The first start takes about 10 minutes (image downloads and build). A restarted codespace keeps its
data and passwords. The log is in `/tmp/pa-navigator-up.log`.

## Cost

Codespaces bills the account that creates the codespace. A personal GitHub account includes free
monthly core-hours; this machine uses 2 core-hours per hour of running. GitHub stops an idle codespace
after its idle timeout; stop or delete it yourself when you're done (github.com/codespaces).

## Showing it to someone

Port 8088 is **private**: only you, signed in to GitHub, can open it. To let someone else in for a
while, open the **Ports** tab, right-click 8088 → **Port Visibility → Public**, and share the address
and a user's password. Set it back to private afterwards. The data is synthetic; the console still
asks everyone to sign in.

## Running it outside a codespace

`DEMO_PUBLIC_URL=http://localhost:8088 bash infra/codespaces/up.sh` runs the same setup on your own
machine behind port 8088 (it's how this was tested). `make demo-lite` is simpler locally.

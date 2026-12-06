# Phase 6 findings: conformance and release

**Exit criterion:** a stranger can clone the repo and bring up `make demo-lite` with one command and
the README alone. **Status:** met (see "Exit check" below).

## What we built

| Piece | Where | What it does |
|---|---|---|
| One-command demo | `make demo-lite`, `Dockerfile`, `docker-compose.yml` (`demo` profile), `scripts/demo_setup.py` | Needs only Docker (5 GB), git and make. Builds the Navigator image, generates this machine's credentials, starts all ten services, migrates, publishes the payer module, loads the policy text and 40 synthetic patients, registers the EHR subscription and signs six demo orders that tour the system |
| Per-machine credentials | `infra/keycloak/realm.template.json`, `scripts/keycloak_realm.py` | The repo holds a realm template with placeholders, never credentials. Each machine generates random passwords and a client secret, and writes the matching secret to `.env` |
| Committed ELM | `infra/payer/HomeOxygenMedicare/elm/` | The payer module loads without a Java toolchain. The loader uses the committed ELM when the CQL's hash matches and recompiles only when the CQL changed |
| Internal vs public Keycloak address | `NAV_OIDC_INTERNAL_URL` | In containers, the browser reaches Keycloak at `localhost:8180` while the API reaches it as `keycloak:8180`; tokens keep the public issuer |
| Hosted demo | `docker-compose.oracle.yml`, `infra/oracle-vm/` (cloud-init, Caddyfile, `up.sh`), `make deploy-oracle` | An Oracle Always Free VM behind Caddy: automatic HTTPS (an sslip.io name, no domain needed), basic auth in front of everything, only 80/443 exposed |
| Demo in the browser | `.devcontainer/`, `docker-compose.codespaces.yml`, `infra/codespaces/` | A GitHub Codespace runs the whole stack on the visitor's own free allowance: no VM, card or install. Caddy puts Keycloak and the console behind one forwarded port; the codespace's public address is worked out at start. Verified in a real codespace (2026-12-06): setup completed, sign-in through GitHub's HTTPS address, the six cases in their expected states |
| Conformance | `scripts/inferno_pas.py`, [conformance/inferno-pas-client.md](conformance/inferno-pas-client.md) | Real golden cases submitted to ONC's hosted Inferno PAS Client Suite v2.2.1 |
| Release docs | [architecture](architecture.md), [threat model](threat-model.md), [agent card](agent-card.md), README (Try it, Production path) | |

## Findings

| # | Finding | What we changed |
|---|---|---|
| 1 | **A stranger couldn't have run it.** Loading needed Python and uv on the host, a JDK to compile the payer's CQL, and the 206 MB of Synthea data and jar (git-ignored) | Everything runs in containers; the ELM is committed with a source hash; the demo uses the 40 hand-built golden patients defined in code |
| 2 | **The Keycloak realm in the repo held passwords and a client secret.** Dev-only, but a public repo keeps them in its history forever | Template plus per-machine generation, done before the first commit, so they never entered history |
| 3 | **Containers can't share the browser's `localhost`.** The API container fetching signing keys from the token's issuer (`localhost:8180`) would have called itself | Separate internal URL for server-to-server calls; Keycloak's `--hostname-backchannel-dynamic` |
| 4 | **Our DTR QuestionnaireResponse wasn't conformant** (no `qr-context`, `intendedUse` or per-answer `information-origin`) | Added all three; see the conformance report |
| 5 | **We didn't recognise a payer that echoes our key as the ClaimResponse identifier** (Inferno) rather than the item trace (br-payer): its approval was escalated | Either echo counts; both are our unique key |
| 6 | **A standard-X12 payer's denial was escalated** under br-payer's profile | Correct fail-closed behaviour: Inferno gets the `x12` profile. Per-payer profiles are the design |
| 7 | **The test kit contradicts itself** on `intendedUse` (DTR 2.1.0's value set vs CRD 2.2.1's code system) | We send the current code; documented, worth reporting upstream |
| 8 | **The containerised demo worker shares the database.** A script driving a case by hand found the worker had already picked up its next step | `inferno_pas.py` waits for the case instead of failing; in general, one worker pool per database |
| 9 | **Our webhook's reply made HAPI retry every notification for a minute.** HAPI parses the reply to its rest-hook PUT as a FHIR resource; ours was plain JSON (`{"status": "queued"}`), so each delivery "failed" ("Invalid JSON content") and was resent about 20 times while holding one of HAPI's two delivery threads. Orders queued behind them waited minutes. Since Phase 2 we had read this as HAPI redelivering, and dedupe hid the cost | The EHR webhook answers with an `OperationOutcome` (`application/fhir+json`), our status in `diagnostics`. Test: `test_webhook_queues_hint_and_dedupes_by_version` checks the reply's shape |
| 10 | **Fresh clone: the worker started before the schema existed** ("relation cases does not exist"). On a warm machine the database was already migrated, which hid it | A one-shot `navigator-migrate` service; the API, worker and Commit Service wait for it to complete |
| 11 | **Fresh clone: publishing the payer module collided with the payer's own startup** (HAPI 409, "client-assigned ID constraint"): br-payer answers `/metadata` before it has loaded its built-in content | Setup waits until the payer holds content; the loader retries 409 and 5xx with backoff. (The duplicate setup in finding 12 may have contributed; both fixes stay) |
| 12 | **Fresh clone: the demo orders were silently lost.** `up -d` also started the one-shot setup service, so two setups ran at once. The second re-sent the EHR subscription; HAPI reset it to `requested` and rebuilt its delivery channel, and orders signed in that gap were dropped ("no delivery channel"). A warm machine already had the subscription and hid it | Setup has its own profile and runs once; registering leaves an identical active subscription alone; setup confirms the webhook received every demo order and re-signs a missed one with a new timestamp (HAPI ignores an identical PUT, so the timestamp is what makes a new version and a new notification; one case per order regardless). The general lesson: a subscription is a best-effort push, so anything that must not be missed needs a reconciliation sweep, which the README's production path now lists |
| 13 | **pass^3 would have measured nothing.** The gateway reuses a recorded answer for an identical input, and the synthetic trials have identical inputs: trials 2 and 3 would have replayed trial 1 | Live runs with k > 1 reuse answers only within the same case (`NAV_LLM_REUSE=case`, set by the eval): a resumed case still doesn't pay twice, but every trial asks the model. Test: `test_case_scoped_reuse_asks_the_model_again_for_another_case` |
| 14 | **A spent free-tier quota was recorded as failed trials.** After the eval's waits, a 429 on every route was scored as the case failing | Quota exhaustion now stops the run without recording (like a payer outage); it resumes from the same eval id after the daily reset |
| 15 | **Payer errors escalated without saying what to fix; no payer authentication** (Inferno 11.6, 11.7, 1.06) | See the [conformance report](conformance/inferno-pas-client.md): readable payer issues on the case, and SMART Backend Services in the Commit Service |
| 16 | **The demo's critic looked hijacked.** In the codespace, the injection case showed "policy critic (AI): met" for criteria the rules marked not_met, exactly what the planted note demanded. No AI had run: the keyless demo uses the offline stand-in, whose critic was a placeholder that said "met" to everything. The safety design held (the rules decide; the contradiction needed acknowledgements), but the screen told the wrong story. Fixing it showed a second trap: the gateway replayed the old stand-in's recorded answers, and the offline evaluation had passed on those replays | The stand-in critic judges each criterion from the draft with the rules' thresholds and cites the matching policy text; it leaves out what the draft can't show. The console names the critic's model ("offline stand-in, not AI" or the AI model). The changed stand-in is a new model, `offline/rules-v2`, so v1's recorded answers can't be replayed as its own, and v1 is refused. Offline golden set re-run with fresh answers: 40/40. Tests: `tests/unit/test_offline_critic.py`, `test_console_names_the_critic_model_and_never_calls_the_stand_in_ai` |
| 17 | **A contradiction was missed when the quote left out its context** (live pass^3, golden case 35, trial 1 of 3). The extractor quoted "PaO2 50 mmHg" without "at rest on room air"; the quote check downgraded both qualifiers, and the conflict check skipped facts of unknown context, so a note contradicting the chart was drafted for approval | A note value of unstated context is still checked against the chart: it conflicts when it matches none of the charted results of that kind and the chart has a resting result. Seven new conflict-suite cases; offline golden 40/40. pass^3 overall 97.5% ([report](evals/phase6-live-pass3.md)) |

## Exit check

Run from a copy of exactly what git would publish (tracked and unignored files: no `.env`, no realm
file, no virtualenv, no Synthea data), under its own Compose project name with every volume removed, on
a Mac with Docker given 5 GB. One command, `make demo-lite`:

- six runs in all; the first five each surfaced a fresh-machine bug (findings 9-12), fixed in turn;
- the sixth: exit 0 in 104 s with images already pulled. Six notifications, six deliveries, no
  delivery failures and no re-signing; all six demo cases reached their expected states (four
  awaiting approval, demo-12 escalated, demo-13 closed with no PA needed) within a second of each other;
- signing in as `dr.lee` through Keycloak's real login form, with the copy's own generated password,
  lands on the console queue showing the six cases.

A first run on a new machine also pulls and builds the images (about 3 GB on disk), which takes longer.

## Not done in this phase

- **The Oracle-hosted demo isn't deployed**, and isn't needed for a free demo any more: the Codespaces
  demo covers that. Its files are written and validate; `make deploy-oracle VM=ubuntu@<ip>` is the one
  step if a permanent address is ever wanted.
- **Inferno**: registration (both auth modes), SMART token checks, approval, denial, operation failure
  and processing errors were run. Pended and subscriptions need a PAS Subscription client and a public
  endpoint; claim updates and payer modifications are product behaviour we don't have; must-support
  coverage wasn't run (see the conformance report). CRD and DTR client suites weren't run: our CRD
  client would need to point at Inferno's CDS service, and DTR needs a SMART app launch the Navigator
  doesn't do.

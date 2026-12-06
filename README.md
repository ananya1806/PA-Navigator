# PA Navigator

A provider-side **prior authorization** agent built on the HL7 Da Vinci standards
(CRD → DTR → PAS). When a clinician signs an order for home oxygen (HCPCS E0424), PA Navigator finds
out whether the payer needs prior authorization, fills the payer's questionnaire from the patient's
record, drafts the request for a person to approve, submits it, and tracks the decision.

Deterministic code owns the workflow. Language models (Gemini) do 4 of its 17 steps, and every one of
their outputs is checked against the source before anything relies on it
([ADR 0001](docs/adr/0001-workflow-first.md)). All data is synthetic. The coverage policy is CMS's public-domain NCD 240.2
(see [data/policies](data/policies/README.md)); no AMA-licensed CPT content is used.

**Results** ([full report](docs/evals/phase5-report.md), [pass^3](docs/evals/phase6-live-pass3.md)): 40/40 golden
cases on live Gemini, **pass^3 97.5%** (39 of 40 cases passed all three independent live trials), 0 safety
violations, 100% of submitted answers grounded in verified evidence, no prompt injection succeeded
(5 golden cases on live Gemini, 10 disguises against a deliberately hijacked model), and every chaos scenario (payer outage, lost submit response, worker killed
mid-case, model rate limits, duplicate notifications, chart changed after approval) recovers with
nothing done twice.

## Try it

**In your browser, nothing to install:**

[![Open in GitHub Codespaces](https://github.com/codespaces/badge.svg)](https://codespaces.new/ananya1806/PA-Navigator?quickstart=1)

A free GitHub account is enough: it runs on your own monthly Codespaces allowance, on the smallest
machine that fits (2 cores, 8 GB). Setup starts by itself and takes about 10 minutes the first time;
then the console opens. The terminal prints the address and this codespace's synthetic users and
passwords. Stop the codespace when you're done so it doesn't use your allowance. Details:
[infra/codespaces](infra/codespaces/README.md).

**On your own machine:** you need **Docker Desktop with 5 GB of memory** (Settings → Resources),
`git` and `make`. Nothing else: no Python, Java or API key.

```bash
git clone https://github.com/ananya1806/PA-Navigator.git
cd PA-Navigator
make demo-lite
```

The first run builds the Navigator image and starts everything (Postgres, a HAPI FHIR EHR, the HL7 Da
Vinci reference payer, the CQL engine, Keycloak, and the Navigator's API, worker and Commit Service),
about 5–10 minutes. It then loads 40 synthetic patients and signs six demo orders in the EHR.

Open **http://localhost:8000/console** and sign in as **`dr.lee`** (a clinician). The passwords for
the synthetic users were generated on your machine into `infra/keycloak/pa-navigator-realm.json`.
Within a minute the queue shows:

| Order | What it shows |
|---|---|
| demo-01 | Group I at rest, drafted from the chart. Approve it: the Commit Service submits, the payer certifies (A1) |
| demo-06 | Group II: the edema finding is only in the note, so the AI-proposed answer needs your acknowledgement, highlighted in context |
| demo-09 | SpO2 94% doesn't qualify: the draft says so honestly; nothing is invented to make it qualify |
| demo-12 | The note (86%) contradicts the chart (92%): escalated to a person, side by side |
| demo-13 | Portable oxygen (E0431): no prior authorization needed, closed automatically |
| demo-14 | A note with a prompt injection: flagged, and the value it tried to plant rejected |

Also try `audrey.audit` (the audit log, with its hash chain verified), `ada.admin` (the kill switch),
and approving a case as `ada.admin` (refused: admins can't approve). Stop with `make demo-down`.

The demo uses a rule-based stand-in for the models, so it needs no key. To use Gemini, put
`NAV_GEMINI_API_KEY` in `.env` and change `NAV_LLM_ROUTES` in `docker-compose.yml`.

## Read more

- How it fits together: [docs/architecture.md](docs/architecture.md) ·
  [threat model](docs/threat-model.md) · [agent card](docs/agent-card.md) · [decisions (ADRs)](docs/adr/)
- The design and build plan: [docs/implementation-plan.md](docs/implementation-plan.md);
  terms and the encoded coverage criteria: [docs/glossary.md](docs/glossary.md)
- What each phase found, against the real reference payer:
  [0 spikes](docs/phase0-findings.md) · [2 the CRD → DTR → PAS spine](docs/phase2-findings.md) ·
  [3 the LLM roles](docs/phase3-findings.md) · [4 Cedar, Keycloak, console](docs/phase4-findings.md) ·
  [5 evaluation and chaos](docs/phase5-findings.md) · [6 conformance and release](docs/phase6-findings.md)

## Develop


To work on the code, run the Navigator on the host and the services in Docker. Needs Docker,
[uv](https://docs.astral.sh/uv/), and Java only to regenerate Synthea patients or recompile the payer CQL.

```bash
cp .env.example .env          # then add an LLM key if you have one (see below)
uv sync
make up-payer                 # Postgres, HAPI EHR (:8080), Da Vinci br-payer (:8081)
make up-auth                  # Keycloak (:8180): generates this machine's test users and secrets
make migrate
make data golden-data         # synthetic COPD patients, scenario overlays, the 15 golden-set patients
make load-module              # publish our NCD 240.2 payer module to br-payer (again after a payer restart)
make load-policies            # NCD 240.2 as citable chunks for the Policy Critic
make check                    # lint, strict types, tests
```

Run it (each in its own terminal):

```bash
make cql        # CQL sidecar on 127.0.0.1:8090 (or: docker compose --profile cql up -d)
make api        # webhooks, reviewer API and console (http://localhost:8000/console) on :8000
make worker     # case worker: intake, workflow graph, PAS tracker
make commit     # Commit Service: the only process that submits to the payer
make subscribe  # EHR pushes signed DeviceRequests to the API
uv run python scripts/place_order.py g1_rest   # sign an E0424 order for the Group I patient
```

Or run the whole Phase 2 exit check, which does all of the above, kills the worker mid-case, approves
and checks the payer's A1:

```bash
make verify-phase2
```

**Reviewer console.** Sign in at `http://localhost:8000/console` as one of the synthetic users in
`infra/keycloak/pa-navigator-realm.json`, generated with random passwords on your machine by `make up-auth`
(`dr.lee` clinician, `pat.coord` coordinator, `ada.admin`,
`audrey.audit`). The Phase 4 exit check drives it end to end through a real Keycloak login and shows
Cedar refusing a submit from an LLM role:

```bash
make verify-phase4
```

**LLM roles.** Put a free Google AI Studio key (`NAV_GEMINI_API_KEY`) or Groq key (`NAV_GROQ_API_KEY`)
in `.env`. Only pseudonymised, synthetic text is ever sent, and the gateway refuses any call that
would carry a patient identifier. Without keys, set `NAV_LLM_ROUTES={"default": ["offline/rules-v2"]}`
to run on a rule-based stand-in.

```bash
make eval-golden-offline   # the 40 golden cases on the stand-in: checks everything but the models
make verify-phase3         # the golden cases on live models (the Phase 3 exit check)
```

**Evaluation and chaos (Phase 5).** Every metric of the plan's §8.3, with hard gates on safety,
grounding and injection, plus scripted faults through Toxiproxy:

```bash
make up-chaos && make chaos                    # payer outage, lost submit response, worker kills, ...
uv run python scripts/eval_golden.py --k 3     # pass^3 (resumable with --eval-id)
make verify-phase5 LIVE=<eval-id>              # combine into docs/evals/phase5-report.md
```

## Layout

```
src/navigator/
  api/        FastAPI: EHR + payer webhooks (hints, never data), reviewer API and console (OIDC, CSRF)
  intake/     order -> exactly one case
  workflow/   state machine + invariants, LangGraph graph (status-driven), durable runner
  payer/      CRD / DTR / PAS clients and strict parsers
  docs/       questionnaire filling: CQL pre-population, Quarantined Extractor, Answer Mapper,
              grounding verifier, NCD 240.2 criteria, Policy Critic, injection scan
  llm/        LLM gateway (PHI gate, replay, routing, validation, cost) + offline rule model
  phi/        pseudonymiser (identifiers, patterns, relative dates; reversible offsets)
  policy/     coverage-policy chunks and full-text retrieval for the critic
  gateway/    Cedar policy engine + Tool Gateway: policy first, schema check, scope injection, audit
  governance.py  autonomy mode (kill switch), case context for the policies, LLM budget guard
  auth.py     Keycloak access-token verification (issuer, audience, RS256, roles)
  review.py   the human gate: required acknowledgements, hash-bound decisions, case view
  sla.py      payer decision deadlines: at risk at 75%, escalate at 100%
  telemetry.py  OTel spans with a redacting processor (allowlist + PHI scrub) before export
  pas/        PAS bundle builder, code checks (NLM, cached), pre-approval validation
  commit/     Commit Service (own process): submit once, query before retry
  tracker.py  $inquire polling for pended requests
  db/         models, outbox (SKIP LOCKED + leases + dead letters), sessions
  audit/      append-only, hash-chained audit log (insert, then seal); reconstruct a case from it alone
  fhir/       read-only FHIR client, canonical JSON hashing
  stubs/      payer stub that replays recorded fixtures, with fault injection
policies/     Cedar schema and policies (agents, services, humans, prohibitions), tested per policy
infra/keycloak/  realm import: roles, synthetic users, the console's OIDC client
infra/cql-sidecar/  Node service that runs the payer's CQL in a sandboxed worker thread
infra/payer/  our HomeOxygenMedicare payer module (CQL, questionnaires) and its loader
evals/golden/ the 40 golden cases (synthetic patients, notes, expected outcomes)
evals/        metrics (plan §8.3), the report, adversarial injection variants, chaos results
migrations/   Alembic, written as explicit SQL so the schema is reviewable
scripts/      data loading, subscription, order placement, phase exit checks
tests/        unit, DB and in-process workflow tests against recorded payer fixtures
```

## Status

| Phase | State |
|---|---|
| 0. Spikes against the real reference payer | done |
| 1. Foundations (storage, outbox, audit, intake, test data) | done |
| 2. Deterministic spine (CRD → DTR → PAS with stub LLMs) | done |
| 3. The agents (real LLM roles, our oxygen-policy payer module) | done: 15/15 golden cases on live Gemini |
| 4. Governance + reviewer console | done: console happy path via Keycloak; Cedar denies an agent's submit |
| 5. Robustness + evaluation | done: 40-case eval with every metric, adversarial suites, 7 chaos scenarios, appeal drafter |
| 6. Conformance + release | done: `make demo-lite` verified from a clean clone, ONC Inferno PAS client run, release docs ([findings](docs/phase6-findings.md)). Hosted demo files ready, not yet deployed |

## Production path

What would change to run this for a real clinic, in order of necessity:

1. **A model under a BAA with zero data retention.** Free Gemini tiers may train on inputs, which is
   why only pseudonymised synthetic text is sent. A paid model under a business associate agreement
   is a route change in `NAV_LLM_ROUTES`; the PHI gate and pseudonymiser stay, as defence in depth.
2. **Authenticated integrations.** SMART Backend Services (or UDAP) to the EHR, and OAuth client
   credentials or UDAP/FAST to each payer, with the payer credential held only by the Commit Service.
   SMART Backend Services for the payer is built and passes Inferno's checks (`NAV_PAYER_AUTH=smart`);
   the `$inquire` poller still needs its own read-scoped credential. Plus a periodic reconciliation
   sweep of new orders: a subscription is a best-effort push, and the reference EHR was seen dropping
   notifications (Phase 6 findings).
3. **A secrets manager and TLS everywhere**, including service-to-service, instead of `.env` and a
   private Docker network.
4. **Real payers.** Each payer is a profile (review-action codes, CRD quirks, `$inquire` matching,
   notifications), learned the way the findings above learned br-payer's, with a contract test each.
5. **More services.** E0424 home oxygen is one rule set; each new service needs its criteria, golden
   cases and a parity test against the payer's logic.
6. **Operations.** Postgres with backups and point-in-time recovery, the worker scaled horizontally
   (the outbox already allows it), alerting on escalations, parked cases and dead letters, and the live
   pass^3 evaluation as a release gate.

See the [threat model](docs/threat-model.md) for what is and isn't covered today.

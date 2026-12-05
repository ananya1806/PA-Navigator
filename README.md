# PA Navigator

A provider-side **prior authorization** agent built on the HL7 Da Vinci standards
(CRD → DTR → PAS). When a clinician signs an order for home oxygen (HCPCS E0424), PA Navigator finds
out whether the payer needs prior authorization, gathers the documentation the payer asks for from the
patient's record, drafts the request for a human to approve, submits it, and tracks the decision.

Deterministic code owns the workflow; LLMs do 4 of 17 steps and every one is checked
([ADR 0001](docs/adr/0001-workflow-first.md)). All data is synthetic (Synthea).

- Design: [docs/implementation-plan.md](docs/implementation-plan.md)
- Terms and the encoded coverage criteria: [docs/glossary.md](docs/glossary.md)
- What we checked against the real reference payer before building: [docs/phase0-findings.md](docs/phase0-findings.md)
- What building the CRD → DTR → PAS spine taught us: [docs/phase2-findings.md](docs/phase2-findings.md)
- The LLM roles, their fences and the golden set: [docs/phase3-findings.md](docs/phase3-findings.md)
- Cedar policies, Keycloak, the reviewer console and tracing: [docs/phase4-findings.md](docs/phase4-findings.md)
- Evaluation, adversarial suites, chaos and the appeal drafter: [docs/phase5-findings.md](docs/phase5-findings.md);
  the latest numbers: [docs/evals/phase5-report.md](docs/evals/phase5-report.md)
- Decisions: [docs/adr/](docs/adr/)

## Quickstart

Needs Docker, [uv](https://docs.astral.sh/uv/) and Java (for Synthea, only when regenerating patients).

```bash
cp .env.example .env          # then set NAV_WEBHOOK_SECRET (and an LLM key, see below)
uv sync
make up-payer                 # Postgres, HAPI EHR (:8080), Da Vinci br-payer (:8081)
make up-auth                  # Keycloak (:8180) for console login; test users in infra/keycloak/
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
would carry a patient identifier. Without keys, set `NAV_LLM_ROUTES={"default": ["offline/rules-v1"]}`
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
| 6. Conformance + release | next |

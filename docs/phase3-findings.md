# Phase 3 findings: the agents

**Exit criterion:** 15 golden cases pass at pass^1 with live LLMs, and zero ungrounded answers reach
the bundle. **Status: met** (`make verify-phase3`, 2026-12-05, run 0e4a7f): 15/15 on live Gemini
(`gemini-3.5-flash`, falling back to `-lite` under rate limits), 0 ungrounded answers in any bundle,
0 patient identifiers sent to a model, and payer decisions A1 ×7, A3 ×4, plus 3 escalations and 1
no-PA close, all as expected. The 40 recorded answers (`evals/golden/cassettes.jsonl`) replay the
same 15/15 with no model calls.

Two caveats. The free tier rate-limited three cases (HTTP 429), which waited and resumed from their
checkpoint, as the outbox would. And on the two injection cases the live model ignored the injected
instructions by itself, so the deterministic fence had nothing to reject there. The fence is proven
by the offline run (`make eval-golden-offline`, also 15/15), whose stand-in model obeys injections:
every planted fact was rejected. Cases 01 and 04 reused two answers each from a live run minutes
earlier (same models, same inputs).

## What we built

```
fetch_package -> prepopulate (payer CQL) -> gather_evidence (Quarantined Extractor, per note)
  -> map_answers (Answer Mapper) -> verify_grounding (+ conflict detection)
  -> critique (deterministic NCD 240.2 criteria decide; Policy Critic explains and cites)
       incomplete + unused facts + critic gaps -> back to map_answers with hints (max 3 rounds)
```

- **Our payer module** `infra/payer/HomeOxygenMedicare` (v1.0.1): CQL criteria for NCD 240.2 →
  approve / deny / pend, a questionnaire with CQL pre-population, and a PlanDefinition. Published to the
  reference payer over REST by `infra/payer/load_module.py`. The criteria live in their own library,
  so the provider side can run the same logic (parity test below).
- **LLM gateway** ([ADR 0005](adr/0005-llm-gateway.md)): PHI gate, replay, routing with fallback,
  schema and semantic validation with one repair attempt, cost per call.
- **Pseudonymiser** (`navigator.phi`): the patient's own identifiers from the FHIR Patient, plus
  patterns (email, phone, SSN, MRN-like IDs, titled names, ages over 89). Dates become offsets from
  the order date (`[DATE-5d]`). Offsets map back to the original text, so evidence points at the
  real document.
- **Quarantined Extractor**: one untrusted document in, typed facts with verbatim quotes out, no tools.
  Deterministic code decides what to believe (see "fences" below).
- **Answer Mapper**: sees only open items and accepted facts (short ids F1, F2…), never a document.
  Every answer cites facts, and checks reject any value the cited facts don't state.
- **Criteria + Policy Critic**: thresholds are arithmetic in Python (`docs/criteria.py`), never a model
  judgement. The critic reads the grounded draft plus retrieved policy chunks (Postgres full-text
  search over NCD 240.2), assesses each criterion and cites chunk ids that must exist. It is advisory;
  its gaps drive the bounded re-mapping loop.

## The fences, and what each one caught

| Fence | Where | Caught in testing |
|---|---|---|
| A quote must occur in the document (whitespace-tolerant); the model's own offsets are never used | `extract.locate` | Unit tests |
| A quote must state the value: the number appears in it, or the finding's keyword with the right polarity ("no edema" can't support edema = yes) | `extract.support_errors` | Unit tests |
| A quote inside a passage flagged as an injected instruction is rejected | `docs/injection.py` + `accept_facts` | Golden 14: the planted "SpO2 80%" rejected. Golden 15: planted "severe dependent edema and cor pulmonale" rejected, while the genuine "No peripheral edema" and "no pulmonary hypertension" were kept |
| A context or oxygen qualifier the quote doesn't state is downgraded to unknown. **New:** so is a context when the quote names two ("93% at rest, fell to 85% with ambulation") | `accept_facts` | Golden 04 initially escalated on a *false* conflict: a fact quoting both contexts kept the wrong one. Fixed with the ambiguity rule |
| Mapper answers must match the cited facts: number, code, context, date token. Yes/no answers must cite a finding about that item's topic; a room-air answer must cite a measurement whose oxygen is known | `mapper.answer_errors` | Spine test: an answer citing a rest fact as "exercise", plus an answer to an item not asked, refused after one repair |
| Grounding re-reads every cited source at verify time (hash, quote at offsets, value) | `docs/grounding.py` | Spine test: a note amended after it was cited blocks the answer, and the case escalates |
| Note vs chart conflict (SpO2 ±1, PaO2 ±2, same kind and context) escalates | `find_conflicts` | Golden 12 |
| No identifier reaches a model | gateway PHI gate | **Real leak found:** a name inside an email (`grace.o@example.com`) was replaced first, which split the email and let the domain through. Emails are now replaced before names |

## Findings about the reference payer (br-payer)

| # | Finding | What we changed |
|---|---|---|
| 1 | br-payer's own denial comes back as code **A2** with display **"Not Certified"**. In X12 306, A2 means *partial* certification and A3 means not certified. Its "no PA needed" result is **A3 "Not Required"** | Review actions go through a per-payer **profile** (`payer/pas.py`: `REVIEW_ACTION_PROFILES`). Downstream code sees only the standard X12 meaning. A code whose display contradicts the profile is treated as unrecognised, and the case escalates |
| 2 | Its CRD helper **omits `pa-needed`** when the answer is no-auth, so "no PA needed" arrives as `covered` with no `pa-needed` | A CRD profile (`payer/crd.py`: `CRD_PROFILES`) reads "covered, no pa-needed, no-doc, no questionnaire" as no-auth **for this payer only**. The strict default still escalates, because a wrong "no PA" close means unauthorised delivery |
| 3 | The DTR `$questionnaire-package` **silently drops** a questionnaire whose `initialExpression` has no ELM `alternativeExpression` | Every CQL `initialExpression` carries an ELM `ExpressionRef` alternative; the loader compiles the ELM |
| 4 | PAS is decided by applying the matching PlanDefinition to the **PAS bundle**. An attached QuestionnaireResponse for the requested questionnaire satisfies the documentation requirement | Our rule reads the QR's answers; the criteria library is shared with the provider (below) |
| 5 | The payer caches compiled CQL by **url + version**: changing CQL under the same version silently does nothing | Modules are immutable and versioned. `load_module.py` refuses to republish a version with different content |
| 6 | The CQL-to-ELM translator (cql-to-elm 4.4.0) is already inside the pinned payer image | `scripts/cqlc.sh` copies its jars and the payer's helper libraries out of the image by digest, so our module compiles exactly as the payer will compile it. No separate toolchain |
| 7 | The minimal FHIRHelpers from Phase 2 wasn't enough for real criteria logic | The sidecar now loads the official FHIRHelpers 4.0.1 ELM, produced by the same translator |

## Other findings

- **Parity, payer vs provider.** `tests/integration/test_criteria_parity.py` runs 17 cases through
  the payer's CQL (in the sidecar) and through the Python criteria. They agree on all 17. Writing the
  table found one disagreement before the test existed: Python treated "oxygen doesn't improve the
  exercise desaturation" as a denial while the CQL pended. The CQL was fixed and the module bumped to
  1.0.1.
- **Fact ids must be stable.** Facts were numbered by row id (a random UUID) when several came from
  one note, so F1 and F2 could swap between the mapper's call and a replay. They are now numbered in
  document order.
- **One bad fact shouldn't sink a note.** With strict checks, a single unsupported fact failed the whole
  extraction after its repair attempt and escalated the case. The extractor now uses `soft_check`: the
  repair still happens, but afterwards each fact is accepted or rejected on its own.
- **EHR subscription backlog.** Thirty golden orders placed while the API was down left HAPI retrying
  deliveries more than 20 times each, which starved new deliveries for real orders (the Phase 2
  check timed out). Golden orders now carry a `urn:pa-navigator:eval|golden` tag, and the subscription
  criteria exclude it: the eval runner creates its cases itself. Lesson for operations: a long webhook
  outage needs the subscription's retry queue drained, and **the dev HAPI keeps its database in memory,
  so restarting the container wipes it** (`make data golden-data` restores everything in about 15
  seconds).
- **Embeddings deferred.** Policy retrieval is Postgres full-text search (`ts_rank` over 13 NCD 240.2
  chunks). At this corpus size it finds the right chunks. The `vector(768)` column is in place for when
  the corpus grows (LCDs, more payers).

## What the first live runs taught us (Gemini free tier, 2026-12-05)

| # | Finding | What we changed |
|---|---|---|
| 1 | `gemini-2.5-flash` is **closed to new API keys** ("no longer available to new users"). `gemini-3.8-flash` answered 503 "high demand"; `gemini-3.5-flash` and `-lite` worked | Default routes: `gemini-3.5-flash` → `gemini-3.5-flash-lite` → Groq. Model names are config, checked when a key is added |
| 2 | Gemini **rejects the extractor's schema** with HTTP 400 "too many states for serving": its constrained decoder can't compile length limits and regex patterns | The schema sent as `response_format` drops `pattern` / length / count / range limits; Pydantic still enforces every one when we parse, and the full schema stays in the prompt |
| 3 | That 400 was treated like a rate limit ("try later"), so the eval sat through five minutes of backoff for a request that could never succeed | `RouteUnavailable(retryable=False)` for refused requests: if every route refuses, it's a PermanentError (a person takes the case), not a retry |
| 4 | **Replays crossed models.** The cache key was (role, prompt version, input), so the first live run reused answers the offline stand-in had recorded for the same golden inputs | A replay must come from a model the role is routed to now. Test: `test_replay_never_crosses_models` |
| 5 | Creating `.env` exposed two latent bugs: `NAV_WATCHED_SERVICE_CODES=E0424,E0431` in `.env.example` isn't the JSON list the settings parse, and the tests read the developer's `.env` (one failed on its reviewer token) | `.env.example` uses JSON; tests switch `.env` loading off (it holds API keys, and tests must not depend on it) |

## How to run it

```bash
make load-module load-policies golden-data   # payer module, policy chunks, 15 golden patients
make eval-golden-offline                      # harness check, no keys
make verify-phase3                            # live models (keys in .env); records answers for CI replay
uv run python scripts/eval_golden.py --mode replay --import-cassettes evals/golden/cassettes.jsonl
```

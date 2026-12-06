# Phase 0 findings (2026-12-05)

Every finding here was observed against running software or a primary source, not documentation alone. Fixtures are in `tests/fixtures/payer/home-oxygen-therapy/`, recorded by `scripts/spike_payer_flow.py`.

## Spike A: br-payer end to end

| Item | Observation | Design impact |
|---|---|---|
| Image | `hlseven/davinci-br-payer@sha256:6074aebc…8c` (arm64, built 2026-07-15). Ready in ~40 s, ~1.3 GB RSS with `-Xmx1g` | Pin the digest in compose |
| CDS services | `appointment-book-crd`, `encounter-discharge-crd`, `encounter-start-crd`, `order-dispatch-crd`, `order-select-crd`, `order-sign-crd` | We call `order-sign-crd` |
| **CRD response shape** | For home oxygen, `cards: []` and **one `systemAction`** that updates the DeviceRequest with a `coverage-information` extension: `covered=covered`, `pa-needed=auth-needed`, `doc-needed=clinical`, `doc-purpose=withpa`, `questionnaire=http://example.org/fhir/Questionnaire/home-o2-std-questionnaire`, `coverage-assertion-id=…` | **The card parser must read `systemActions`**, not just cards. Treat "no coverage-information at all" as *unknown*, never as "no PA needed" |
| DTR scenario API | Variants are embedded in `GET /api/dtr/scenarios` (`variants[].parameters`). There is no `/requests/{type}` path, contrary to the docs | Fixture recorder updated |
| DTR `$questionnaire-package` | `canonical` and `combined` return Questionnaire + Library + ValueSet. **`order` returns an empty package** for this scenario | Use the questionnaire canonical from CRD's coverage-information (the normal flow) |
| **Library content** | Libraries ship **both `text/cql` and `application/elm+json`** | **Spike B resolved:** a Node `cql-execution` sidecar can evaluate the ELM directly. No Java translator needed |
| PAS `$submit` | HTTP 200, a Bundle with ClaimResponse `outcome=complete`. Item review action **A4 (Pending)** at `item.adjudication.extension[reviewAction].extension[reviewActionCode]`, with an administration reference number `AUTH-PEND0002` | Decision router reads the per-item review action |
| PAS identifiers | `ClaimResponse.identifier` is a **new** trace number, not the submitted `Claim.identifier` | Query-before-retry has to use `$inquire` query-by-example (patient + provider + service), not identifier lookup alone |
| PAS `$inquire` | HTTP 200, returns `Parameters` with the stored response | Usable for tracking and idempotent retry |
| Pending auto-resolution | Configurable; we run with `PAS_PENDED_RESOLUTION_DELAY_SECONDS=120` | Exercises the tracker path |

## Spike C: Medicare home oxygen criteria (primary source)

Source: CMS Coverage API, NCD 240.2 *Home Use of Oxygen*, version 2, effective 2021-09-27 (`data/policies/ncd-240.2-v2.json`). No API key needed.

The **LCD endpoint (`/v1/data/lcd/`) returns 401** unless the caller first accepts AMA CPT / ADA CDT / AHA UB-04 licence terms to get a token. Accepting licence terms is the project owner's decision, so for now the system uses the NCD only. See `docs/glossary.md` for the encoded criteria.

Findings that change the design:

1. **Conflict rule is in the policy itself:** "When the arterial blood gas and the oximetry studies are both used … and the results are conflicting, the arterial blood gas study is the preferred source." That's a deterministic rule we can encode. A conflict between a *note* and a *structured result* still escalates.
2. **No fixed outpatient recency window.** Inpatient: test within 2 days of discharge. Outpatient: "during the period when the treating practitioner notes signs and symptoms". Recency is therefore **flagged for human judgement**, not auto-decided. (The LCD may add specifics, so revisit if its licence is accepted.)
3. **The test must be ordered and evaluated by the treating practitioner**, and a DME supplier isn't a qualified tester. This is a documentation fact the questionnaire should capture (performer of the test).
4. **Non-covered indications** (angina without hypoxemia, breathlessness without cor pulmonale or hypoxemia, severe PVD, terminal illness unless it affects breathing) are explicit, so they're good negative test cases.
5. Group I has **three pathways** (rest, sleep, exercise), with use limits on the sleep and exercise pathways. Group II requires PaO2 56–59 or SaO2 89% **plus** one of: dependent edema suggesting CHF, pulmonary hypertension / cor pulmonale, or erythrocythemia with hematocrit > 56%.

## Spike D: loading our own rule module over REST

- `PUT` a Library (**`text/cql` only**) and a PlanDefinition with `useContext[focus]=E0431` → CRD fires for E0431 with our rule's output. Deleting the PlanDefinition stops it, so the match is real.
- **The payer caches compiled CQL by Library url+version.** Changing the CQL under the same version has no effect. Publishing it as a **new version** (`Library/…|1.0.1`) and pointing the PlanDefinition at `url|version` takes effect immediately.
- **Decision:** rule modules are immutable and versioned. `infra/payer/load_module.py` publishes a new Library version on every change and repoints the PlanDefinition. This also gives an audit property: every payer decision can be traced to an exact rule version.
- **No fork of br-payer is needed.**

## Still the project owner's decisions

- Accounts: Oracle Cloud, Stedi, Google AI Studio, Groq, Langfuse (each needs your own sign-up).
- ~~Whether to accept the CMS Coverage API licence terms (AMA/ADA/AHA) to unlock LCD text.~~ Decided in Phase 6: no. The CPT licence is personal and non-transferable, which a public repository and third-party model calls can't honour; the public-domain NCD is enough. See `data/policies/README.md`.

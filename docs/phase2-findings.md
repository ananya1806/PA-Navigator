# Phase 2 findings: the deterministic spine

**Exit criterion:** a Group I patient goes RECEIVED → … → SUBMITTED → A1 with stub LLMs, and a
worker-kill test resumes correctly. **Status: met** (`make verify-phase2`, against the live HAPI EHR,
the Da Vinci reference payer and the CQL sidecar).

```
RECEIVED -> ELIGIBILITY_CHECKED -> REQUIREMENTS_KNOWN -> DOCS_IN_PROGRESS -> DRAFT_READY
  -> AWAITING_APPROVAL -> SUBMITTING -> SUBMITTED -> APPROVED -> CLOSED_APPROVED   (A1, AUTH-0003)
```

The worker is hard-killed (exit 137) as it enters `prepopulate`. A fresh worker picks the message up
after the lease expires and resumes from the checkpoint: CRD and DTR are not called again.

## What building against the real reference payer taught us

| # | Finding | What we changed |
|---|---|---|
| 1 | br-payer's `$inquire` is **query-by-example on patient / provider / service**. An inquiry with an identifier it has never seen still returns the latest matching ClaimResponse, which can belong to a different claim | The Commit Service and tracker adopt a ClaimResponse **only if its echoed item trace number equals our idempotency key**. The key goes into `Claim.identifier` and the item trace before hashing. Test: `test_inquire_match_on_someone_elses_claim_is_not_adopted` |
| 2 | A request **without** the completed questionnaire comes back **A4 (pended)** with a `CommunicationRequest` asking for it, and those pended items are **not** auto-resolved by the delay timer. With our QuestionnaireResponse attached (as `Claim.supportingInfo`), the same request comes back **A1** | The bundle always carries the QR. The A4 → `$inquire` tracking path is covered in-process (`test_pended_case_is_tracked_with_inquire_until_a1`) |
| 3 | The authorization number for A1 sits in `reviewAction.number`, not in `preAuthRef` (for A4 it is in `administrationReferenceNumber`) | The parser reads `preAuthRef`, then `reviewAction.number`, then the administration reference |
| 4 | The payer's **own example** PAS request fails PAS-profile `$validate` with 85 issues (HCPCS CodeSystem not loaded, R5 cross-version extensions) | Profile validation can't be a hard gate yet. Blocking checks are now ours: references resolve, idempotency key present, HCPCS / ICD-10-CM real (NLM, cached), NPI check digit, QR completed for the CRD questionnaire, plus **base R4** `$validate` on our own EHR. PAS-profile conformance is reported as "not checked" until Phase 6 installs the IG locally |
| 5 | Validating on the payer's server would send PHI **before a human approved anything** | Validation runs only on our own EHR server. Nothing reaches the payer before approval |
| 6 | LangGraph's default checkpoint durability is **async**. The first worker-kill run **lost the checkpoint** of the last finished node and restarted from START. Idempotent nodes made the outcome correct, but it was not the resume we claim | Runs use `durability="sync"`. The exit check asserts the resume point from the worker log |
| 7 | The DTR library `include`s FHIRHelpers but the package doesn't ship it. The only functions used are primitive conversions | A minimal FHIRHelpers ELM written for the project (unwrap `.value`), documented in `infra/cql-sidecar/README.md`. Production loads the official one |
| 8 | "CQL failed" and "CQL sidecar unreachable" need different handling | The sidecar reports bad or runaway payer logic as 422, so those items fall through to documentation. An unreachable sidecar is transient and the step is retried, so answers aren't silently lost |
| 9 | HAPI **redelivers** subscription notifications that failed while our API was down. A stale one arriving after a reset was correctly recorded as an order revision (`intake.order_revised`), not a new case | Verified the behaviour. The exit script deletes the order before starting, so runs are deterministic |

## Design shape that came out of it

- **Status-driven graph.** After every node, the router reads the case status from Postgres and
  goes to the node that owns it. Postgres stays the single source of truth. A case can always be
  re-run from START, and a human moving a case needs no graph surgery.
- **Each node is idempotent by status.** A node that re-runs after a crash (work committed,
  checkpoint not yet written) sees the status has moved on and does nothing.
- **Separation of powers.** The case worker never claims `commit.*` topics. Only the Commit Service
  process submits, and only it can move `SUBMITTING → SUBMITTED` (enforced in `transition()`).
- **Approvals bind the bundle hash.** A stale hash is refused at the API (409). A bundle edited
  after approval is refused by the Commit Service (`InvariantViolation`, nothing sent).

## Deferred, on purpose

- Eligibility is a local Coverage check. Stedi 270/271 arrives with that integration.
- PAS-profile `$validate` → Phase 6 (install the PAS IG on the local EHR).
- The Answer Mapper and Policy Critic are stubs. Phase 3 replaces them behind the same interfaces.
- Reviewer auth is a dev token. Phase 4 brings Keycloak and the console.
- What an order **revision** does to an in-flight case is recorded but not yet acted on. Phase 4
  decides: re-evaluate before approval, escalate after.

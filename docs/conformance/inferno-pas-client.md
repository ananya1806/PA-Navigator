# Conformance: Inferno Da Vinci PAS Client Suite v2.2.1

ONC's hosted Inferno ([inferno.healthit.gov](https://inferno.healthit.gov/test-kits/davinci-pas/), PAS
Test Kit v0.16.0, US Core 6.1.0), 2026-12-06, in two sessions: "Other Authentication" (registration,
approval, denial, operation failure, processing errors) and "SMART Backend Services" (registration,
approval over an authenticated `$submit`, and Inferno's review of our token requests). Inferno plays the payer: our
Navigator runs a real golden case (CRD and DTR against the local reference payer, the model roles,
grounding, the bundle builder, a clinician's hash-bound approval) and the Commit Service submits it to
Inferno's simulated PAS endpoint. Driven by [`scripts/inferno_pas.py`](../../scripts/inferno_pas.py);
the requests and responses are saved under `evals/inferno/` when it runs. Synthetic data only.

## Results

| Group | Test | Result | Notes |
|---|---|---|---|
| 1 Client registration (other auth) | 1.06 non-standard authentication | ❌ fail | Answered "false" honestly: at the time the Navigator sent no payer authentication. **Closed by the SMART session below** |
| | 1.07 registers Inferno as the PAS server | ✅ pass | |
| 1 Client registration (SMART) | 1.01 registers as a SMART confidential asymmetric client | ✅ pass | Our public JWKS (ES384); the private key never leaves the machine |
| | 1.02 registers Inferno as the PAS server | ✅ pass | |
| 14 Authentication (SMART) | 14.01 SMART token requests | ✅ pass | Inferno checked our signed client assertions |
| | 14.02 SMART token use | ✅ pass | The `$submit` carried the issued token |
| 3.1 Approval (SMART) | 3.1.01 submits with `$submit` | ✅ pass | Authenticated: discovery, client assertion, token, `$submit` |
| | 3.1.02 displays the request as approved | ✅ pass | `CLOSED_APPROVED` on A1 |
| | 3.1.03 request Bundle conformance | ❌ fail (kit conflict) | Same single `intendedUse` error |
| | 3.1.04 response Bundle conformance | ✅ pass | |
| 11.1 Approval | 11.1.01 submits with `$submit` | ✅ pass | |
| | 11.1.02 displays the request as approved | ✅ pass | Case closes `CLOSED_APPROVED` on Inferno's A1 |
| | 11.1.03 request Bundle conformance | ❌ fail (kit conflict) | Only remaining error: the `intendedUse` code, see below |
| | 11.1.04 response Bundle conformance | ✅ pass | |
| 11.2 Denial | 11.2.01 submits | ✅ pass | |
| | 11.2.02 displays the request as denied | ✅ pass | `DENIED` on A3; our criteria said it qualifies, so an appeal is drafted (`APPEAL_DRAFTED`), never sent |
| | 11.2.03 request Bundle conformance | ❌ fail (kit conflict) | Same single error |
| | 11.2.04 response Bundle conformance | ✅ pass | |
| 11.6 Operation failure | 11.6.01 submits and receives an OperationOutcome (HTTP 400) | ✅ pass | |
| | 11.6.02 handles the failure appropriately | ✅ pass | The case escalates with the payer's issues in one line ("payer rejected the submission (HTTP 400): error required: …"); the full OperationOutcome stays on the submission record for technical staff |
| | 11.6.03 OperationOutcome structure | ✅ pass | |
| 11.7 Processing errors | 11.7.01 submits and receives ClaimResponse.error entries | ✅ pass | Inferno's response echoes our key through a `{{FHIRPath}}` token, so it is recognised as ours |
| | 11.7.02 handles the errors appropriately | ✅ pass | Escalated, never read as a decision: "payer could not process the request: 15 Required application data missing (itemSequence=1)" |
| | 11.7.03 request Bundle conformance | ❌ fail (kit conflict) | Same single `intendedUse` error |
| | 11.7.04 response Bundle conformance | ✅ pass | |

Every failure left is either the kit conflict below or a scenario we haven't built for. Not run:

- **11.3 pended, and 10/13 subscriptions.** In PAS 2.2.1 a pended decision arrives as a full-resource
  notification to a Subscription the client creates; Inferno doesn't accept `$inquire` here. We track
  pends by polling `$inquire` (br-payer refuses PAS Subscriptions, Phase 4). Running these needs two
  things: the PAS Subscription client and notification parsing (feature work), and a public HTTPS
  endpoint Inferno can call (the hosted demo, or a tunnel).
- **11.4 claim updates, 11.5 payer modifications.** Product behaviour we don't have (resubmitting a
  changed request, accepting payer-modified items), not a conformance fix.
- **12 must-support coverage** (many varied submissions) and **16 visual attestation**.

## What Inferno found, and what changed

| # | Finding | Change |
|---|---|---|
| 1 | **Our DTR QuestionnaireResponse wasn't conformant.** It lacked the `qr-context` references (the order and coverage it answers), the `intendedUse` extension, and an `information-origin` on every answer; it carried a `qr-coverage` extension DTR 2.1 no longer defines | The bundle builder now adds all three (`pas/bundle.py`). Origin per answer: `auto` for the payer's CQL, `override` if a person changed a CQL answer, `manual` otherwise. Answers our models drafted from notes are `manual`: DTR has no code for "drafted by software from free text", and a clinician reviewed them (decisive ones individually) and attested to the bundle |
| 2 | **We didn't recognise Inferno's approval.** Our parser trusted a ClaimResponse only if it echoed our idempotency key as the item trace number (br-payer does). Inferno echoes it as `ClaimResponse.identifier` instead, so the Commit Service escalated (fail closed) | A ClaimResponse is ours if our key comes back in either place. The key is a UUID unique to one bundle version, so either is unambiguous; `$inquire` responses about other claims still don't match. Test: `test_claim_response_identifying_our_key_by_identifier_is_ours` |
| 3 | **Inferno's denial was escalated.** It sends standard X12 `A3 "Not Certified"`; under br-payer's profile A3 means "Not Required", so the display contradicted the code and the decision was untrusted | Working as designed: a payer's review-action vocabulary is a per-payer profile. Inferno is a standard-X12 payer (`x12` profile) and its denial is read correctly |
| 4 | **The CRD document-reason codes moved.** `withpa` was in `CodeSystem/temp`; CRD 2.2.1 moved it to `CodeSystem/coverage-information-codes` with the display "Include in prior authorization" | Uses the 2.2.1 code system and display |
| 5 | **A payer error was only "unrecognised".** A 4xx escalated with raw text, and a ClaimResponse carrying `error` entries escalated as "no trusted review action": safe, but it didn't say what to fix | The case now names the payer's issues (OperationOutcome severity, code and diagnostics; ClaimResponse error codes and items). Processing errors are checked before the decision, so they can never be read as one. Tests: `test_operation_failure_escalates_with_the_payers_issues`, `test_processing_errors_escalate_and_name_the_errors` |
| 6 | **No payer authentication** (1.06) | SMART Backend Services in the Commit Service (`payer/smart.py`): ES384 client assertions, token cached until near expiry, one retry with a fresh token on 401, a refused assertion is permanent. Key per machine (`scripts/smart_keys.py`, git-ignored); `NAV_PAYER_AUTH=smart`. Only the submitting process loads the key. Tests: `tests/unit/test_smart_auth.py` |

## The one remaining error: a version conflict inside the kit

Inferno validates the QuestionnaireResponse against DTR 2.1.0's profile, which binds `intendedUse`
to CRD's `DocReason` value set **version 2.1.0**, but it has loaded CRD's code system **version 2.2.1**:

- `CodeSystem/temp#withpa` (what the 2.1.0 value set lists) is rejected as an unknown code in the 2.2.1
  `temp` code system;
- `CodeSystem/coverage-information-codes#withpa` (where 2.2.1 moved it) is rejected as not in the 2.1.0
  value set.

No coding satisfies both. We send the current CRD 2.2.1 code. Worth reporting to the test kit
([issues](https://github.com/inferno-framework/davinci-pas-test-kit/issues)).

## Warnings left (non-blocking)

`dom-6` (resources without narrative, a best-practice recommendation), a PAS supporting-info category
code system the validator couldn't resolve, and identifier type codes outside FHIR's base value set.

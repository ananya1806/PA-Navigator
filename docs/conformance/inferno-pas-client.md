# Conformance: Inferno Da Vinci PAS Client Suite v2.2.1

ONC's hosted Inferno ([inferno.healthit.gov](https://inferno.healthit.gov/test-kits/davinci-pas/), PAS
Test Kit v0.16.0, "Other Authentication", US Core 6.1.0), 2026-12-06. Inferno plays the payer: our
Navigator runs a real golden case (CRD and DTR against the local reference payer, the model roles,
grounding, the bundle builder, a clinician's hash-bound approval) and the Commit Service submits it to
Inferno's simulated PAS endpoint. Driven by [`scripts/inferno_pas.py`](../../scripts/inferno_pas.py);
the requests and responses are saved under `evals/inferno/` when it runs. Synthetic data only.

## Results

| Group | Test | Result | Notes |
|---|---|---|---|
| 1 Client registration | 1.06 non-standard authentication | ❌ fail | **True gap.** The Navigator sends no authentication to the payer (the reference payer requires none). Answered "false" honestly. Production path: OAuth client credentials or UDAP, held only by the Commit Service |
| | 1.07 registers Inferno as the PAS server | ✅ pass | |
| 11.1 Approval | 11.1.01 submits with `$submit` | ✅ pass | |
| | 11.1.02 displays the request as approved | ✅ pass | Case closes `CLOSED_APPROVED` on Inferno's A1 |
| | 11.1.03 request Bundle conformance | ❌ fail (kit conflict) | Only remaining error: the `intendedUse` code, see below |
| | 11.1.04 response Bundle conformance | ✅ pass | |
| 11.2 Denial | 11.2.01 submits | ✅ pass | |
| | 11.2.02 displays the request as denied | ✅ pass | `DENIED` on A3; our criteria said it qualifies, so an appeal is drafted (`APPEAL_DRAFTED`), never sent |
| | 11.2.03 request Bundle conformance | ❌ fail (kit conflict) | Same single error |
| | 11.2.04 response Bundle conformance | ✅ pass | |

Not run: 11.3 pended (needs the `$inquire` poller pointed at Inferno), 11.4–11.7 (claim updates, payer
modifications, operation failure, processing errors), 10/13 subscriptions (we track pends by polling,
not PAS notifications; see the Phase 4 findings), 12 must-support coverage (needs many varied
submissions), 16 visual attestation. Those are the next conformance work.

## What Inferno found, and what changed

| # | Finding | Change |
|---|---|---|
| 1 | **Our DTR QuestionnaireResponse wasn't conformant.** It lacked the `qr-context` references (the order and coverage it answers), the `intendedUse` extension, and an `information-origin` on every answer; it carried a `qr-coverage` extension DTR 2.1 no longer defines | The bundle builder now adds all three (`pas/bundle.py`). Origin per answer: `auto` for the payer's CQL, `override` if a person changed a CQL answer, `manual` otherwise. Answers our models drafted from notes are `manual`: DTR has no code for "drafted by software from free text", and a clinician reviewed them (decisive ones individually) and attested to the bundle |
| 2 | **We didn't recognise Inferno's approval.** Our parser trusted a ClaimResponse only if it echoed our idempotency key as the item trace number (br-payer does). Inferno echoes it as `ClaimResponse.identifier` instead, so the Commit Service escalated (fail closed) | A ClaimResponse is ours if our key comes back in either place. The key is a UUID unique to one bundle version, so either is unambiguous; `$inquire` responses about other claims still don't match. Test: `test_claim_response_identifying_our_key_by_identifier_is_ours` |
| 3 | **Inferno's denial was escalated.** It sends standard X12 `A3 "Not Certified"`; under br-payer's profile A3 means "Not Required", so the display contradicted the code and the decision was untrusted | Working as designed: a payer's review-action vocabulary is a per-payer profile. Inferno is a standard-X12 payer (`x12` profile) and its denial is read correctly |
| 4 | **The CRD document-reason codes moved.** `withpa` was in `CodeSystem/temp`; CRD 2.2.1 moved it to `CodeSystem/coverage-information-codes` with the display "Include in prior authorization" | Uses the 2.2.1 code system and display |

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

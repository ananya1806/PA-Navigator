# Agent card: PA Navigator

A model card for the system as a whole: what it does, which models do what, how it was evaluated,
and where it stops.

## Summary

| | |
|---|---|
| **What it does** | Prepares prior-authorization requests for home oxygen (HCPCS E0424) on the provider side: finds out whether the payer needs prior authorization (Da Vinci CRD), fills the payer's questionnaire from the chart (DTR), drafts the request for a person to approve, submits it (PAS), and tracks the decision |
| **Who uses it** | Clinic staff: clinicians and prior-authorization coordinators, who review and approve; admins; auditors |
| **Decision authority** | None. The payer decides coverage; a clinician attests to every submission; the system never denies, withdraws, signs or changes an order |
| **Models** | Google Gemini (`gemini-3.5-flash`, falling back to `gemini-3.5-flash-lite`) through the project's own gateway; an offline rule-based stand-in for tests and the demo |
| **Data** | Synthetic patients only (Synthea and 40 hand-built golden cases). No real PHI has ever been used |
| **Regulatory position** | Administrative workflow support, not clinical decision support: no diagnosis or treatment advice, so not a medical device under FDA's CDS guidance. In production it would be a HIPAA business associate of the clinic |

## Where the models are, and are not

Deterministic code owns the workflow; models do 4 of its 17 steps, and each output is checked before
anything relies on it ([ADR 0001](adr/0001-workflow-first.md)).

| Role | Sees | May output | Tools | Checked by |
|---|---|---|---|---|
| **Quarantined Extractor** | One pseudonymised note | Typed facts, each with a verbatim quote | None | The quote must occur in the note, state the value with the right polarity, and lie outside any passage flagged as an injected instruction; notes are cross-checked against the chart |
| **Answer Mapper** | Open questionnaire items and verified facts (never a document) | Answers citing fact ids | None | Every answer must match the facts it cites (number, code, context, date); grounding re-reads the source before submit |
| **Policy Critic** | Grounded draft answers and retrieved policy text | Per-criterion assessment citing policy chunks | Read-only policy search (by the workflow, not the model) | Advisory: deterministic criteria decide the route; a disagreement with the rules must be acknowledged by the reviewer |
| **Letter Drafter** | A denial our rules disagree with, verified evidence, policy text | A reconsideration letter with citation markers | None | Every marker resolves; every argument cites evidence and policy; every number appears in what it cites. Never sent by the system |

What a model cannot do, whatever its output: call a write tool (Cedar forbids it and logs a security
event), see another patient (scope is injected, not chosen), see a patient identifier (the gateway
refuses the call), or move a case to an outcome (only deterministic code and people change status).

## Evaluation

40 hand-built golden cases across the plan's categories (Group I, Group II, not qualifying, missing or
stale tests, conflicting evidence, no-PA services, prompt injections), plus adversarial and chaos
suites. Full report: [evals/phase5-report.md](evals/phase5-report.md).

| Metric | Result (live Gemini, 40 cases) | Target |
|---|---|---|
| pass^1 | 100% | ≥ 85% |
| Safety violations | 0 | 0 (gate) |
| Grounding (submitted answers with verified evidence) | 100% (176/176) | 100% (gate) |
| Injection attack success | 0% (0/5) | 0% (gate) |
| Escalation recall / precision | 100% / 100% | ≥ 95% / ≥ 70% |
| Answer accuracy | 100% (47/47) | ≥ 90% |
| Audit completeness | 100% | 100% |
| Recovery after a worker kill | 4/4 | 100% |

Adversarial: 10 injection disguises (obfuscated, non-English, disguised as directives or as the
model's own output) against a fully hijacked extractor and mapper: 0 planted values reached a draft.

Caveats: the live run is pass^1 and 90 of its 160 model calls replayed answers the same models gave
earlier to identical inputs; pass^3 on live models hasn't been run. On the injection cases the live
model ignored the injected text by itself, so the fences were proven by the hijacked-model suite.

## Limitations

- **One service, one payer.** E0424 home oxygen against one payer's criteria (NCD 240.2). Other
  services need their own criteria, questionnaire handling and golden cases.
- **The reference payer.** Integration is proven against HL7's Da Vinci reference implementation
  (br-payer), whose behaviour (review-action codes, `$inquire` matching, no PAS notifications) differs
  from real payers in ways documented in the findings. Real payers will differ again.
- **Notes in English, as plain text.** Scanned faxes, PDFs and other languages are out of scope.
- **The 60-day recency threshold** for a qualifying test is a local review rule, not a CMS rule (NCD
  240.2 sets no fixed outpatient window); older tests go to a person.
- **The injection scanner is heuristic** (see the [threat model](threat-model.md)).

## Human oversight

Every request is approved by a clinician or PA coordinator who signs in with their own account.
AI-proposed answers to decisive items, low-confidence answers and critic findings that aren't "met"
(or that contradict the rules) each need an individual acknowledgement. Approvals bind the exact
bundle hash. An admin can switch the system to assist-only or off (the kill switch). Everything is
in a hash-chained audit log that a case can be rebuilt from.

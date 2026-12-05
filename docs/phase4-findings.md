# Phase 4 findings: governance and the reviewer console

**Exit criterion:** a full happy path driven from the console, and an injected "submit" attempt from
an LLM role is denied by Cedar and audited. **Status: met** (`make verify-phase4`, 2026-12-05) against
the live stack: HAPI EHR, Da Vinci br-payer, the CQL sidecar and Keycloak 26.4.

```
1. g2_chf order signed in the EHR -> case drafted to AWAITING_APPROVAL (offline rule model)
2. LLM role's injected pas.submit refused by Cedar: ... forbidden by forbid.agents-write
   audited: tool.pas.submit denied + security.forbidden_action, both citing forbid.agents-write
3. dr.lee signed in through Keycloak (code + PKCE); case page shows highlighted evidence, the bundle
   to be sent and 2 item(s) to acknowledge: item:g2.edema, criterion:G1-REST
   stale form refused (403), missing acknowledgement refused (422); approved with every item
   acknowledged and the attestation
4. Commit Service permitted by services.commit-submit-approved; submitted once; payer said A1
   path: RECEIVED -> ... -> AWAITING_APPROVAL -> SUBMITTING -> SUBMITTED -> APPROVED -> CLOSED_APPROVED
   approval recorded for clinician (from the token), flags ['fast_approval_with_flagged_items']
5. admin couldn't approve (403); clinician can't open the audit log (403); the auditor sees the
   security event; audit chain verified
```

The check uses the Group II patient (`g2_chf`) on purpose. Its edema finding exists only in a note, so
the draft has an AI-proposed answer to a decisive item, and the acknowledgement rule runs against
the real stack. The Group I patient's answers all come from the payer's CQL, so nothing is flagged.

What "an LLM role attempts a submit" means here. Our LLM roles have no tool channel: the extractor
emits typed facts and the mapper emits typed answers, so no model output can name a tool. The exit
check therefore plays a *compromised* role: it calls the Tool Gateway as `agent:answer_mapper` with
an injected instruction in the arguments. That tests the second line of defence, the one that would
matter if the first were ever bypassed.

## What we built

| Piece | Where | What it does |
|---|---|---|
| Cedar policies | `policies/*.cedar`, `policies/schema.cedarschema` | 15 policies in 4 files (agents, services, humans, prohibitions). Default deny; `forbid` beats `permit`; requests are schema-validated, and an invalid one is a deny |
| Policy engine | `gateway/policy.py` | cedarpy behind the Phase 2 `Policy` interface. Every decision carries the `@id`s of the policies that made it |
| Tool Gateway | `gateway/tools.py` | Asks Cedar **before** parsing arguments. Write tools (`pas.submit` T2; `ehr.write`, `order.modify`, `request.withdraw`, `sign` T3) are registered so an attempt reaches the policy. Their bodies raise if ever run. A denied write is a `security.forbidden_action` |
| Case context | `governance.py` | What the policies see (patient, open/closed, approval and bundle hashes, autonomy mode, LLM usage) is read from Postgres, never from the caller |
| LLM guard | `governance.LlmGuard`, `llm/gateway.py` | `llm.complete` is a Cedar decision before every call, replays included: kill switch, per-case budget (25 calls / 60k tokens), open case |
| Commit Service | `commit/service.py` | Asks Cedar (`pas.submit` as `service:commit`) before each attempt and records the permitting policy on the audit row |
| Autonomy modes | `settings_flags.autonomy_mode` | `normal`; `assist_only` (every answer acknowledged, no automatic no-PA close); `off` (no model calls, no submissions). Admin-only, audited |
| Identity | `auth.py`, `infra/keycloak/` | Keycloak realm with `clinician`, `pa_coordinator`, `admin`, `auditor`. RS256 access tokens checked for issuer, audience, expiry and signature; unknown roles are dropped |
| Reviewer API | `api/app.py`, `review.py` | Identity from the token (the body can no longer name the approver). Cedar on view/decide/admin |
| Console | `api/console.py`, `api/templates/` | OIDC code flow with PKCE, state and nonce; signed session cookie with identity only; CSRF token on every form. Queue, case page, autonomy page, audit page |
| Anti-rubber-stamping | `review.required_acks` | Approval needs a separate acknowledgement for every AI answer to a decisive item, every answer under 0.8 confidence, every critic finding that isn't "met", and every critic finding that disagrees with the rules. In `assist_only` mode, every answer. Approvals within 20 s of first viewing a case with flagged items are flagged in the audit log (a metric, not a block) |
| SLA timers | `sla.py`, worker | The payer's clock starts at submission (72 h expedited / 7 days standard). The worker's sweep marks `at_risk` at 75% and escalates at 100% |
| Payer notifications | `/webhooks/payer`, `tracker.handle_payer_notification` | A notification only triggers `$inquire` for the case whose trace number it carries (or every pended case if it names none). Its content is never trusted |
| Tracing | `telemetry.py` | OTel spans on graph nodes, outbox messages, tool calls, LLM calls and payer calls. A redacting processor sits in front of every exporter. Langfuse over OTLP when keys are set |

## Findings

| # | Finding | What we changed |
|---|---|---|
| 1 | **cedarpy ignores `@id` annotations**: decisions name policies `policy0`, `policy1`, ... by position | The loader requires exactly one `@id("...")` per policy, maps positions to ids, and refuses duplicates. `test_every_policy_is_tested` fails if a policy has no allow/deny case |
| 2 | **The reference payer can't deliver PAS notifications.** It lists Subscription in its CapabilityStatement and ships the IG's `PASSubscriptionExample`, but creating a topic-based subscription fails: `HAPI-0013: Subscription.criteria contains invalid/unsupported resource type` | `scripts/register_payer_subscription.py` reports the refusal. The `$inquire` poller remains the mechanism. The webhook is built and tested for a payer that does notify |
| 3 | **Keycloak's login cookies are `Secure` even on http://localhost.** Browsers send them (localhost is a secure context); Python's cookie jar doesn't, and the login fails with `cookie_not_found` | The exit check's scripted browser treats localhost as secure, as browsers do. Nothing changed in the app |
| 4 | **A check run's order leaks into the next run.** Phase 4's check left its order active. The EHR redelivered it into Phase 2's check, whose chaos hook then killed the worker on the wrong case | Both checks delete every scenario order first, and Phase 4's also cleans up after itself |
| 5 | **`from __future__ import annotations` broke FastAPI dependencies** that reference a local function (`Depends(api_user)` became an unresolvable string, so the request parsed as a 422) | Removed from `api/app.py`. Nested dependencies must be real objects at definition time |
| 6 | **Exception spans would leak data.** OTel records `exception.message` and the stack trace by default, and our error messages quote things like a payer's OperationOutcome | The redactor keeps only `exception.type`; span status descriptions are scrubbed. A LangGraph interrupt (an approval pause) is recorded as `node.paused`, not as an error |
| 7 | **The kill switch also stops approved submissions.** The plan's policy sketch forbids `pas.submit` when autonomy is off. A case already approved and in SUBMITTING then escalates instead of submitting | Kept, as designed: "off" is a full stop. Test `test_kill_switch_also_blocks_a_submission_already_approved` documents it. A person resubmits after the switch is back on |
| 8 | **The critic can contradict the rules, silently.** Looking at the console, the G1-REST row read "rules: not_met" (SpO2 89% is above 88%) and, two rows down, "policy critic (AI): met". The outcome was right (the rules decide, and G2 qualified), but nothing pointed the reviewer at the contradiction | A critic finding that disagrees with the rules gets a "disagrees with the rules" marker and becomes a required acknowledgement. Test `test_critic_disagreeing_with_the_rules_is_flagged`; the live check now acknowledges `criterion:G1-REST` |

## Policy decisions worth defending in an interview

- **Cedar before argument parsing.** A forbidden call is refused by policy whatever it carries, so a
  payload crafted to break the argument parser never reaches it.
- **Context from the database, defaults that narrow.** A field the caller forgets falls back to
  "case closed, no approval, autonomy off". A bug can only remove access, never add it.
- **Write tools are registered but never run.** Without registration, an agent's submit attempt
  would be an "unknown tool" error. Registered, it becomes a policy decision with an id, risk tier
  and security event, which is what an auditor needs. The tool bodies raise `InvariantViolation`.
- **Separation of duties.** Admins switch autonomy but can't approve; auditors read everything and
  change nothing; only clinicians and PA coordinators decide. A token claiming `llm_agent` or
  `service` gets neither, because only the four human roles are mapped.
- **The session cookie holds identity, not tokens.** It is signed, HttpOnly and SameSite=Lax, and
  expires with the access token (15 min). Keycloak's SSO session makes re-login seamless.

## How to run it

```bash
make up-payer up-auth            # + Keycloak on 127.0.0.1:8180 (realm imported at start)
make migrate load-policies
make verify-phase4               # the exit check above (offline rule model; add ARGS=--live for .env routes)
make api                         # then open http://localhost:8000/console
```

Test users and their passwords are generated per machine by `make up-auth` (`scripts/keycloak_realm.py`) into
`infra/keycloak/pa-navigator-realm.json`, which is git-ignored and readable only by you.

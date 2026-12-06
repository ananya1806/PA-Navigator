"""Commit Service: submit an approved bundle exactly once (§5.3, query before retry).

Runs as its own process (`python -m navigator.commit`) that claims only `commit.*` topics, so the
agent side of the system has no code path to the payer's submit endpoint.

For one approved bundle:
1. Lock the case; it must be SUBMITTING. Re-check the approval: the approval's bundle_hash must equal
   the stored bundle's hash, and the stored bundle must still hash to that value. Then ask Cedar
   (`pas.submit` as `service:commit`): the policy repeats the approval check and adds the kill switch.
   A deny escalates the case and is audited as a security event.
2. If an earlier attempt has no recorded response (we timed out: outcome unknown), ask the payer with
   $inquire first. Adopt a ClaimResponse ONLY if its echoed item trace number is our idempotency key.
3. Otherwise record `submissions(attempt=n)` BEFORE calling $submit, then call it (no auto-retry).
4. On a response: store it, move SUBMITTING -> SUBMITTED (only this service may), resume the graph.
   On a 4xx: escalate with the payer's OperationOutcome. On a timeout: leave the attempt open and let
   the outbox retry, which goes back to step 2. After `max_submit_attempts`, escalate.
"""
from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from navigator.audit.chain import AuditRecord, append
from navigator.config import Settings
from navigator.db.models import Case, Submission
from navigator.db.models import CaseStatus as S
from navigator.db.outbox import enqueue
from navigator.errors import InvariantViolation, PermanentError, TransientError
from navigator.fhir.canonical import content_hash
from navigator.gateway.policy import Policy, default_policy
from navigator.governance import audit_denial, case_context
from navigator.payer.pas import PasClient, PasDecision, outcome_summary, parse_claim_response
from navigator.sla import due_from
from navigator.workflow.nodes import TOPIC_CASE_RESUME, TOPIC_COMMIT_SUBMIT, escalate
from navigator.workflow.transitions import check_submittable, transition

log = logging.getLogger(__name__)
ACTOR = "service:commit"
TOPICS = [TOPIC_COMMIT_SUBMIT]


def _record(s: Session, case_id: uuid.UUID, sub_id: uuid.UUID, status: int, response: dict[str, Any],
            dec: PasDecision, how: str) -> None:
    sub = s.get(Submission, sub_id)
    assert sub is not None
    sub.http_status, sub.response_json = status, response
    sub.review_action, sub.auth_number, sub.payer_claim_id = dec.review_action, dec.auth_number, dec.claim_response_id
    case = s.get(Case, case_id)
    if case is not None and case.decision_due_at is None:  # the payer's clock starts at submission (§5.5)
        case.decision_due_at = due_from(datetime.now(UTC), case.priority)
    transition(s, case_id, S.SUBMITTING, S.SUBMITTED, ACTOR, f"{how}: {dec.review_action} ({dec.claim_response_id})")
    append(s, AuditRecord(actor=ACTOR, action=f"pas.{how}", case_id=case_id,
                          resource=f"ClaimResponse/{dec.claim_response_id}", decision=dec.review_action,
                          input_hash=sub.idempotency_key, output_hash=content_hash(response),
                          details={"attempt": sub.attempt, "auth_number": dec.auth_number,
                                   "payer_sent": dec.raw_actions}))
    enqueue(s, TOPIC_CASE_RESUME, {"case_id": str(case_id), "reason": "submitted"},
            dedupe_key=f"case.resume:{case_id}:submitted:{sub_id}")


def handle_submit(factory: sessionmaker[Session], pas: PasClient, settings: Settings,
                  payload: dict[str, Any], policy: Policy | None = None) -> str:
    case_id, bundle_id = uuid.UUID(payload["case_id"]), uuid.UUID(payload["bundle_id"])
    policy = policy or default_policy()

    # 1. preconditions, attempt bookkeeping
    with factory() as s, s.begin():
        case = s.execute(select(Case).where(Case.id == case_id).with_for_update()).scalar()
        if case is None or case.status != S.SUBMITTING:
            return f"noop: case is {case.status if case else 'missing'}"
        bundle, _approval = check_submittable(s, case_id)
        if bundle.id != bundle_id:
            raise InvariantViolation(f"commit request for bundle {bundle_id}, but the approved bundle is {bundle.id}")
        attempts = s.execute(select(Submission).where(Submission.bundle_id == bundle_id)
                             .order_by(Submission.attempt)).scalars().all()
        unknown = [a for a in attempts if a.http_status is None]
        body, key = bundle.bundle_json, bundle.idempotency_key
        open_attempt = unknown[-1].id if unknown else None
        n = len(attempts) + 1
        ctx = case_context(s, case_id)

    resource = f"Case/{case_id}"
    decision = policy.authorize(ACTOR, "pas.submit", resource, ctx)
    if not decision.allowed:
        audit_denial(factory, ACTOR, "pas.submit", resource, case_id, decision, "T2",
                     autonomy_mode=ctx.get("autonomy_mode"))
        escalate(factory, case_id, f"submission refused by policy ({decision.reason})", ACTOR)
        return f"escalated: policy denied ({', '.join(decision.policy_ids)})"

    # 2. outcome unknown from an earlier attempt: query before retry
    if open_attempt is not None:
        try:
            inquiry = pas.inquire(body)  # TransientError -> outbox retry
        except PermanentError as e:
            # The payer won't answer the question "did you get it?". Resubmitting blind could create a
            # duplicate, so a person confirms with the payer (fail closed). Found in Phase 5's chaos run.
            escalate(factory, case_id, f"outcome of an earlier submit is unknown and the payer refused $inquire: "
                     f"{e}"[:1000], ACTOR)
            return "escalated: outcome unknown, $inquire refused"
        found = parse_claim_response(inquiry, key, settings.payer_review_action_profile)
        if found.matched and found.review_action:
            with factory() as s, s.begin():
                _record(s, case_id, open_attempt, 200, inquiry, found, "adopted")
            return f"adopted {found.review_action} from $inquire"
        log.info("case %s: $inquire found no claim with trace %s; safe to resubmit", case_id, key)

    if n > settings.max_submit_attempts:
        escalate(factory, case_id, f"{n - 1} submit attempts without a confirmed outcome", ACTOR)
        return "escalated: attempts exhausted"

    # 3. write the attempt BEFORE the call. But not while the payer is known to be down: an attempt row
    #    with no response means "outcome unknown", and here nothing would have been sent.
    pas.ready()
    sub_id = uuid.uuid4()
    with factory() as s, s.begin():
        s.add(Submission(id=sub_id, case_id=case_id, bundle_id=bundle_id, idempotency_key=key, attempt=n))
        append(s, AuditRecord(actor=ACTOR, action="pas.submit_attempt", case_id=case_id, input_hash=key,
                              decision="permitted", policy_ids=tuple(decision.policy_ids), details={"attempt": n}))
    try:
        response = pas.submit(body)
    except TransientError:
        raise  # attempt stays open (http_status NULL); the retry starts with $inquire
    except PermanentError as e:
        with factory() as s, s.begin():
            sub = s.get(Submission, sub_id)
            assert sub is not None
            sub.http_status, sub.response_json = e.status_code or 400, {"error": str(e)[:4000]}
        # The case shows the payer's issues in a line; the full response stays on the submission record
        # (and so in the audit trail) for technical staff.
        why = outcome_summary(str(e)) or str(e)
        escalate(factory, case_id, f"payer rejected the submission (HTTP {e.status_code or 400}): {why}"[:1000], ACTOR)
        return "escalated: payer rejected"

    # 4. record the decision
    dec = parse_claim_response(response, key, settings.payer_review_action_profile)
    with factory() as s, s.begin():
        if dec.matched and dec.errors:
            # The payer couldn't process the request (ClaimResponse.error): nothing was decided. Fail closed.
            sub = s.get(Submission, sub_id)
            assert sub is not None
            sub.http_status, sub.response_json = 200, response
            case = s.execute(select(Case).where(Case.id == case_id).with_for_update()).scalar_one()
            transition(s, case_id, case.status, S.ESCALATED, ACTOR,
                       f"payer could not process the request: {'; '.join(dec.errors)}"[:1000], event="escalated")
            return "escalated: payer processing errors"
        if not dec.matched or dec.review_action is None:
            sub = s.get(Submission, sub_id)
            assert sub is not None
            sub.http_status, sub.response_json = 200, response
            case = s.execute(select(Case).where(Case.id == case_id).with_for_update()).scalar_one()
            transition(s, case_id, case.status, S.ESCALATED, ACTOR,
                       f"payer response did not echo our trace ({dec.item_traces}) or had no trusted review "
                       f"action (payer sent {dec.raw_actions})",
                       event="escalated")
            return "escalated: unrecognised response"
        _record(s, case_id, sub_id, 200, response, dec, "submitted")
    return f"submitted: {dec.review_action}"

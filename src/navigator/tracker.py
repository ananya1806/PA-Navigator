"""Step 15: track a PENDED request with $inquire until the payer decides (or the SLA runs out).

Payer notifications are hints; this poller is the safety net that catches a lost one. Each poll is
recorded in `inquiries`. Only a ClaimResponse that echoes our idempotency key as its item trace
number counts.
"""
from __future__ import annotations

import json
import uuid
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from navigator.audit.chain import AuditRecord, append
from navigator.config import Settings
from navigator.db.models import Case, Inquiry, PasBundle, Submission
from navigator.db.models import CaseStatus as S
from navigator.db.outbox import enqueue
from navigator.fhir.canonical import content_hash
from navigator.payer.pas import PasClient, parse_claim_response
from navigator.workflow.nodes import TOPIC_CASE_RESUME, TOPIC_PAS_INQUIRE
from navigator.workflow.transitions import transition

ACTOR = "service:pas-tracker"


def _claim_responses(body: Any) -> list[dict[str, Any]]:
    """ClaimResponses in a subscription notification (a history Bundle, R4 backport), at any depth."""
    out: list[dict[str, Any]] = []
    if isinstance(body, dict):
        if body.get("resourceType") == "ClaimResponse":
            out.append(body)
        for v in body.values():
            out += _claim_responses(v)
    elif isinstance(body, list):
        for v in body:
            out += _claim_responses(v)
    return out


def handle_payer_notification(s: Session, body: Any) -> str:
    """The payer says a pended request changed. A hint only: we never trust its content, we run
    $inquire now (instead of at the next poll) for the case it names. A notification we can't tie
    to a case (heartbeat, id-only payload) nudges every PENDED case: cheap, and never wrong."""
    pended = s.execute(select(Case.id, PasBundle.idempotency_key).join(Submission, Submission.case_id == Case.id)
                       .join(PasBundle, PasBundle.id == Submission.bundle_id)
                       .where(Case.status == S.PENDED, Submission.review_action == "A4")).all()
    responses = _claim_responses(body)
    text = json.dumps(responses)
    targets = {cid for cid, key in pended if key in text} if responses else {cid for cid, _ in pended}
    stamp = content_hash(body)[:16]
    for cid in sorted(targets):
        enqueue(s, TOPIC_PAS_INQUIRE, {"case_id": str(cid)}, dedupe_key=f"pas.inquire:{cid}:notify:{stamp}")
    append(s, AuditRecord(actor="service:payer-webhook", action="pas.notification", decision=f"{len(targets)} case(s)",
                          output_hash=content_hash(body), details={"claim_responses": len(responses),
                                                                   "cases": [str(c) for c in sorted(targets)]}))
    return f"{len(targets)} inquiry(ies) queued"


def handle_inquire(factory: sessionmaker[Session], pas: PasClient, settings: Settings, payload: dict[str, Any]) -> str:
    case_id = uuid.UUID(payload["case_id"])
    with factory() as s:
        case = s.get(Case, case_id)
        if case is None or case.status != S.PENDED:
            return f"noop: case is {case.status if case else 'missing'}"
        sub = s.execute(select(Submission).where(Submission.case_id == case_id, Submission.review_action == "A4")
                        .order_by(Submission.created_at.desc()).limit(1)).scalar_one()
        bundle = s.get(PasBundle, sub.bundle_id)
        assert bundle is not None
        body, key, sub_id = bundle.bundle_json, bundle.idempotency_key, sub.id

    response = pas.inquire(body)
    dec = parse_claim_response(response, key, settings.payer_review_action_profile)

    with factory() as s, s.begin():
        case = s.execute(select(Case).where(Case.id == case_id).with_for_update()).scalar_one()
        if case.status != S.PENDED:
            return "noop: decided concurrently"
        inq = Inquiry(case_id=case_id, submission_id=sub_id, http_status=200, claim_response_id=dec.claim_response_id,
                      review_action=dec.review_action, auth_number=dec.auth_number, matched=dec.matched,
                      response_json=response)
        s.add(inq)
        s.flush()
        append(s, AuditRecord(actor=ACTOR, action="pas.inquire", case_id=case_id, decision=dec.review_action,
                              output_hash=content_hash(response), details={"matched": dec.matched}))
        if dec.matched and dec.review_action in ("A1", "A3"):
            to = S.APPROVED if dec.review_action == "A1" else S.DENIED
            transition(s, case_id, S.PENDED, to, ACTOR, f"$inquire: {dec.review_action}, auth {dec.auth_number}")
            enqueue(s, TOPIC_CASE_RESUME, {"case_id": str(case_id), "reason": "decided"},
                    dedupe_key=f"case.resume:{case_id}:decided:{inq.id}")
            return f"decided: {dec.review_action}"
        if dec.matched and dec.review_action not in (None, "A4"):
            transition(s, case_id, S.PENDED, S.ESCALATED, ACTOR,
                       f"$inquire: payer review action {dec.review_action} needs a human", event="escalated")
            return f"escalated: {dec.review_action}"
        overdue = s.execute(select(func.now() > Case.decision_due_at).where(Case.id == case_id)).scalar()
        if overdue:
            case.sla_state = "breached"
            transition(s, case_id, S.PENDED, S.ESCALATED, ACTOR, "payer decision overdue (SLA breached)",
                       event="escalated")
            return "escalated: SLA breached"
        enqueue(s, TOPIC_PAS_INQUIRE, {"case_id": str(case_id)}, dedupe_key=f"pas.inquire:{case_id}:{inq.id}",
                delay_seconds=settings.inquiry_interval_seconds)
        return "still pended"

"""The case state machine (§3.1) and its invariants. Every status change goes through `transition`.

`transition` is a compare-and-set (UPDATE ... WHERE status = expected), so two writers racing on one
case cannot both win; the loser gets InvariantViolation. Invariants enforced here:

1. Only the Commit Service (actor `service:commit`) moves SUBMITTING -> SUBMITTED.
2. Entering SUBMITTING requires an approval whose bundle_hash equals the stored bundle's hash, and
   the stored bundle's hash must still match its content.
3. No agent (actor `agent:*`) can move a case to DENIED, CLOSED_NO_PA or CANCELLED_BY_HUMAN.
4. ESCALATED is reachable from every non-terminal state.
"""
from __future__ import annotations

import uuid

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from navigator.audit.chain import AuditRecord, append
from navigator.db.models import Approval, CaseEvent, PasBundle
from navigator.db.models import CaseStatus as S
from navigator.errors import InvariantViolation
from navigator.fhir.canonical import content_hash

ALLOWED: dict[str, set[str]] = {
    S.RECEIVED: {S.ELIGIBILITY_CHECKED},
    S.ELIGIBILITY_CHECKED: {S.REQUIREMENTS_KNOWN},
    S.REQUIREMENTS_KNOWN: {S.CLOSED_NO_PA, S.DOCS_IN_PROGRESS},
    S.DOCS_IN_PROGRESS: {S.DRAFT_READY},
    S.DRAFT_READY: {S.AWAITING_APPROVAL, S.DOCS_IN_PROGRESS},
    S.AWAITING_APPROVAL: {S.DOCS_IN_PROGRESS, S.CANCELLED_BY_HUMAN, S.SUBMITTING},
    S.SUBMITTING: {S.SUBMITTED},
    S.SUBMITTED: {S.APPROVED, S.PENDED, S.DENIED},
    S.PENDED: {S.APPROVED, S.DENIED},
    S.DENIED: {S.APPEAL_DRAFTED},
    S.APPEAL_DRAFTED: {S.AWAITING_APPROVAL},
    S.APPROVED: {S.CLOSED_APPROVED},
    S.ESCALATED: {S.DOCS_IN_PROGRESS, S.CANCELLED_BY_HUMAN},
}
TERMINAL = {S.CLOSED_NO_PA, S.CLOSED_APPROVED, S.CANCELLED_BY_HUMAN}
HUMAN_OR_PAYER_ONLY = {S.DENIED, S.CLOSED_NO_PA, S.CANCELLED_BY_HUMAN}


def allowed(frm: str, to: str) -> bool:
    if to == S.ESCALATED:
        return frm not in TERMINAL and frm != S.ESCALATED
    return to in ALLOWED.get(frm, set())


def latest_bundle(session: Session, case_id: uuid.UUID) -> PasBundle | None:
    return session.execute(select(PasBundle).where(PasBundle.case_id == case_id)
                           .order_by(PasBundle.version.desc()).limit(1)).scalar()


def approval_for(session: Session, bundle: PasBundle) -> Approval | None:
    return session.execute(select(Approval).where(Approval.bundle_id == bundle.id)
                           .order_by(Approval.created_at.desc()).limit(1)).scalar()


def check_submittable(session: Session, case_id: uuid.UUID) -> tuple[PasBundle, Approval]:
    bundle = latest_bundle(session, case_id)
    if bundle is None:
        raise InvariantViolation(f"case {case_id}: no bundle to submit")
    if content_hash(bundle.bundle_json) != bundle.bundle_hash:
        raise InvariantViolation(f"case {case_id}: stored bundle v{bundle.version} no longer matches its hash")
    appr = approval_for(session, bundle)
    if appr is None or appr.decision != "approve":
        raise InvariantViolation(f"case {case_id}: bundle v{bundle.version} has no approval")
    if appr.bundle_hash != bundle.bundle_hash:
        raise InvariantViolation(f"case {case_id}: approval was for a different bundle hash")
    return bundle, appr


def transition(session: Session, case_id: uuid.UUID, frm: str, to: str, actor: str,
               reason: str | None = None, event: str = "transition") -> None:
    if not allowed(frm, to):
        raise InvariantViolation(f"transition {frm} -> {to} is not allowed")
    if to in HUMAN_OR_PAYER_ONLY and actor.startswith("agent:"):
        raise InvariantViolation(f"{actor} may not move a case to {to}")
    if frm == S.SUBMITTING and to == S.SUBMITTED and actor != "service:commit":
        raise InvariantViolation("only the Commit Service may record a submission")
    if to == S.SUBMITTING:
        check_submittable(session, case_id)
    updated = session.execute(
        text("UPDATE cases SET status = :to, sub_status = NULL, updated_at = now() "
             "WHERE id = :id AND status = :frm RETURNING id"),
        {"to": to, "id": case_id, "frm": frm}).scalar()
    if updated is None:
        raise InvariantViolation(f"case {case_id} is not in {frm} (concurrent change?)")
    session.add(CaseEvent(case_id=case_id, from_status=frm, to_status=to, event=event, actor=actor, reason=reason))
    append(session, AuditRecord(actor=actor, action="case.transition", case_id=case_id,
                                decision=f"{frm}->{to}", details={"reason": reason} if reason else {}))

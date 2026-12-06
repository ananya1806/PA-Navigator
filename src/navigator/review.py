"""The human gate (plan §4.2, §6.6): what a reviewer sees, what they must acknowledge, and the
hash-bound decision. The JSON API and the console both call these, so the rules can't diverge.

- Identity comes from the verified token (`auth.User`), never from the request.
- Every decision is a Cedar check (`case.decide`): clinicians and PA coordinators only.
- An approval names the bundle hash the reviewer saw. If the bundle changed since, it's refused.
- Approving needs an individual acknowledgement of every flagged item: an AI-proposed answer to a
  decisive item, confidence under 0.8, a critic finding that isn't "met", or (in assist_only
  mode) every answer. The server enforces this; the console's checkboxes are only the UI for it.
"""
from __future__ import annotations

import hmac
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from navigator.audit.chain import AuditRecord, append, append_standalone
from navigator.auth import User
from navigator.db import outbox
from navigator.db.models import (
    Answer,
    AnswerAck,
    AppealDraftRow,
    Approval,
    AuditEntry,
    Case,
    CaseEvent,
    Critique,
    Evidence,
    Extraction,
    Inquiry,
    LlmCall,
    PasBundle,
    PolicyChunk,
    Submission,
)
from navigator.db.models import CaseStatus as S
from navigator.docs.criteria import CRITERIA, DECISIVE_ITEMS, value_of
from navigator.fhir.canonical import content_hash
from navigator.gateway.policy import Policy
from navigator.governance import autonomy_mode, case_context
from navigator.workflow.nodes import TOPIC_CASE_RESUME
from navigator.workflow.transitions import latest_bundle

LOW_CONFIDENCE = 0.8
DECISIONS = ("approve", "request_changes", "cancel")
ATTESTATION = ("I reviewed the evidence behind each answer and attest that this request reflects the "
               "patient's medical record.")


class ReviewError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


@dataclass
class Decided:
    approval_id: uuid.UUID
    decision: str
    seconds_since_first_view: int | None
    flags: list[str] = field(default_factory=list)


def authorize(s: Session, policy: Policy, user: User, action: str, case_id: uuid.UUID | None) -> None:
    """Cedar decision for a person; denials are audited and raise ReviewError(403)."""
    ctx = case_context(s, case_id) if case_id else {"autonomy_mode": autonomy_mode(s)}
    resource = f"Case/{case_id}" if case_id else "console"
    d = policy.authorize(user.principal, action, resource, ctx, user.roles)
    if not d.allowed:
        # Audited in its own transaction: the caller's is about to roll back.
        append_standalone(sessionmaker(bind=s.get_bind()), AuditRecord(
            actor=user.principal, action=f"policy.{action}", case_id=case_id, resource=resource,
            decision="denied", policy_ids=tuple(d.policy_ids),
            details={"reason": d.reason, "roles": list(user.roles), "sub": user.sub}))
        raise ReviewError(403, f"your role ({', '.join(user.roles) or 'none'}) may not {action}")


def required_acks(s: Session, case_id: uuid.UUID, mode: str | None = None) -> dict[str, str]:
    """item key -> why it needs an individual acknowledgement."""
    mode = mode or autonomy_mode(s)
    out: dict[str, str] = {}
    for a in s.execute(select(Answer).where(Answer.case_id == case_id, Answer.status.in_(("verified", "edited")))
                       .order_by(Answer.link_id)).scalars():
        key = f"item:{a.link_id}"
        if a.method == "llm" and a.link_id in DECISIVE_ITEMS:
            out[key] = "AI-proposed answer to a decisive criterion"
        elif a.confidence is not None and a.confidence < LOW_CONFIDENCE:
            out[key] = f"low confidence ({a.confidence:.2f})"
        elif mode == "assist_only":
            out[key] = "assist-only mode: every answer is acknowledged individually"
    rnd = s.execute(select(func.max(Critique.round)).where(Critique.case_id == case_id,
                                                           Critique.source == "llm")).scalar()
    if rnd is not None:
        rules = rule_statuses(s, case_id, rnd)
        for c in s.execute(select(Critique).where(Critique.case_id == case_id, Critique.round == rnd,
                                                  Critique.source == "llm").order_by(Critique.criterion)).scalars():
            key = f"criterion:{c.criterion}"
            if c.status != "met":
                out[key] = f"policy critic: {c.status}" + (f" ({c.gap})" if c.gap else "")
            elif rules.get(c.criterion, "met") != "met":
                # The rules decide; but a critic that calls "met" what the rules don't is exactly what a
                # rubber-stamping reviewer would miss, so it's flagged (found reviewing the console).
                out[key] = f"policy critic says met; the rules say {rules[c.criterion]}"
    return out


def rule_statuses(s: Session, case_id: uuid.UUID, rnd: int) -> dict[str, str]:
    return {c.criterion: c.status for c in s.execute(select(Critique).where(
        Critique.case_id == case_id, Critique.round == rnd, Critique.source == "rules")).scalars()}


def acknowledged(s: Session, bundle_id: uuid.UUID, user: User) -> set[str]:
    return set(s.execute(select(AnswerAck.item).where(AnswerAck.bundle_id == bundle_id,
                                                      AnswerAck.user_sub == user.sub)).scalars())


def _first_view(s: Session, case_id: uuid.UUID, user: User) -> datetime | None:
    return s.execute(select(func.min(AuditEntry.ts)).where(
        AuditEntry.case_id == case_id, AuditEntry.actor == user.principal,
        AuditEntry.action == "console.case_viewed")).scalar()


def decide(s: Session, policy: Policy, user: User, case_id: uuid.UUID, *, bundle_hash: str, decision: str,
           attestation_text: str, comments: str | None, acks: list[str], fast_seconds: int = 20) -> Decided:
    """Record a reviewer decision. Caller owns the transaction (commit on success)."""
    if decision not in DECISIONS:
        raise ReviewError(422, f"decision must be one of {DECISIONS}")
    case = s.execute(select(Case).where(Case.id == case_id).with_for_update()).scalar()
    if case is None:
        raise ReviewError(404, "no such case")
    authorize(s, policy, user, "case.decide", case_id)
    role = user.approver_role
    if role is None:  # unreachable while the policy and APPROVER_ROLE_ORDER agree; fail closed anyway
        raise ReviewError(403, "no approving role")
    if case.status != S.AWAITING_APPROVAL:
        raise ReviewError(409, f"case is {case.status}, not awaiting approval")
    bundle = latest_bundle(s, case_id)
    if bundle is None or not hmac.compare_digest(bundle.bundle_hash, bundle_hash):
        raise ReviewError(409, "the bundle changed since you reviewed it; reload")
    if decision == "approve" and attestation_text.strip() != ATTESTATION:
        raise ReviewError(422, "approval needs the attestation")
    if decision != "approve" and not (comments or "").strip():
        raise ReviewError(422, "say what should change (or why the request is cancelled)")

    needed = required_acks(s, case_id)
    unknown = set(acks) - set(needed)
    if unknown:
        raise ReviewError(422, f"not flagged items: {', '.join(sorted(unknown))}")
    have = acknowledged(s, bundle.id, user)
    for item in sorted(set(acks) - have):
        s.add(AnswerAck(case_id=case_id, bundle_id=bundle.id, item=item, user_sub=user.sub))
        append(s, AuditRecord(actor=user.principal, action="review.acknowledged", case_id=case_id,
                              resource=item, input_hash=bundle.bundle_hash, details={"why": needed[item]}))
    missing = sorted(set(needed) - have - set(acks))
    if decision == "approve" and missing:
        raise ReviewError(422, "acknowledge each flagged item first: " + ", ".join(missing))

    first = _first_view(s, case_id, user)
    seconds = int((datetime.now(UTC) - first).total_seconds()) if first else None
    flags = []
    if decision == "approve" and needed and (seconds is None or seconds < fast_seconds):
        flags.append("fast_approval_with_flagged_items")  # a monitored metric, not a block (§6.6)
    appr = Approval(id=uuid.uuid4(), case_id=case_id, bundle_id=bundle.id, bundle_hash=bundle.bundle_hash,
                    approver_sub=user.sub, approver_role=role, attestation_text=attestation_text,
                    decision=decision, comments=comments)
    s.add(appr)
    append(s, AuditRecord(actor=user.principal, action="approval.recorded", case_id=case_id,
                          resource=f"bundle/v{bundle.version}", decision=decision, input_hash=bundle.bundle_hash,
                          policy_ids=("humans.reviewers-decide",),
                          details={"sub": user.sub, "role": role, "attestation": attestation_text,
                                   "acknowledged": sorted(needed), "seconds_since_first_view": seconds,
                                   "flags": flags}))
    outbox.enqueue(s, TOPIC_CASE_RESUME, {"case_id": str(case_id), "reason": f"approval:{decision}"},
                   dedupe_key=f"case.resume:{case_id}:approval:{appr.id}")
    return Decided(appr.id, decision, seconds, flags)


# ------------------------------------------------------------------------------------------- read side

def bundle_summary(bundle: PasBundle) -> dict[str, Any]:
    """What will be sent: resource counts and the answers in the QuestionnaireResponse."""
    resources = [e.get("resource", {}) for e in bundle.bundle_json.get("entry", [])]
    counts = Counter(r.get("resourceType", "?") for r in resources)
    qr = next((r for r in resources if r.get("resourceType") == "QuestionnaireResponse"), None)

    def items(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out = []
        for n in nodes:
            if n.get("answer"):
                out.append({"link_id": n["linkId"], "text": n.get("text"), "value": value_of(n["answer"])})
            out += items(n.get("item", []))
        return out

    return {"id": str(bundle.id), "version": bundle.version, "hash": bundle.bundle_hash,
            "idempotency_key": bundle.idempotency_key, "resource_count": len(resources),
            "resource_types": dict(sorted(counts.items())), "answers": items(qr.get("item", [])) if qr else [],
            "validation": bundle.validation_report}


def critic_label(s: Session, case_id: uuid.UUID) -> str:
    """Who wrote the critic's findings, as the console names them: the model, never a generic "AI".
    The offline stand-in (no API key, e.g. the demo) is rule-based, so it is not called AI."""
    alias = s.execute(select(LlmCall.model_alias).where(
        LlmCall.case_id == case_id, LlmCall.role == "policy_critic", LlmCall.status == "ok")
        .order_by(LlmCall.created_at.desc()).limit(1)).scalar()
    if alias is None:
        return "policy critic"
    if alias.startswith("offline/"):
        return "policy critic (offline stand-in, not AI)"
    return f"policy critic (AI: {alias.split('/', 1)[-1]})"


def case_view(s: Session, case_id: uuid.UUID, notes: dict[str, str | None] | None = None) -> dict[str, Any]:
    """Everything the console shows for one case. `notes` maps DocumentReference refs to their
    current text (fetched by the caller), so evidence can be shown in place."""
    case = s.get(Case, case_id)
    if case is None:
        raise ReviewError(404, "no such case")
    evidence = {e.id: e for e in s.execute(select(Evidence).where(Evidence.case_id == case_id)).scalars()}
    mapper_call = s.execute(select(LlmCall).where(LlmCall.case_id == case_id, LlmCall.role == "answer_mapper",
                                                  LlmCall.status == "ok").order_by(LlmCall.created_at.desc())
                            .limit(1)).scalar()
    answers = []
    for a in s.execute(select(Answer).where(Answer.case_id == case_id).order_by(Answer.link_id)).scalars():
        ev = [evidence[i] for i in a.evidence_ids if i in evidence]
        answers.append({
            "link_id": a.link_id, "value": value_of(a.answer), "method": a.method, "status": a.status,
            "confidence": a.confidence, "decisive": a.link_id in DECISIVE_ITEMS,
            "model": (f"{mapper_call.model_alias} · {mapper_call.prompt_version}"
                      if a.method == "llm" and mapper_call else None),
            "evidence": [{"id": str(e.id), "kind": e.kind, "source": e.source_ref, "quote": e.quote,
                          "start": e.start_offset, "end": e.end_offset, "value": e.value, "verified": e.verified}
                         for e in ev]})
    # Notes with every cited span marked, if the caller could read them and they haven't changed.
    spans: dict[str, list[tuple[int, int]]] = {}
    hashes: dict[str, str] = {}
    for e in evidence.values():
        if e.kind == "text_span" and e.start_offset is not None and e.end_offset is not None:
            spans.setdefault(e.source_ref, []).append((e.start_offset, e.end_offset))
            hashes[e.source_ref] = e.source_hash
    documents = []
    for ref, ranges in sorted(spans.items()):
        text = (notes or {}).get(ref)
        changed = text is not None and content_hash({"text": text}) != hashes[ref]
        documents.append({"ref": ref, "segments": _segments(text, ranges) if text and not changed else None,
                          "changed": changed})

    rounds = s.execute(select(func.max(Critique.round)).where(Critique.case_id == case_id)).scalar()
    crits = s.execute(select(Critique).where(Critique.case_id == case_id, Critique.round == rounds)
                      .order_by(Critique.source.desc(), Critique.criterion)).scalars().all() if rounds else []
    chunk_ids = {c for cr in crits for c in cr.chunk_ids}
    chunks = {c.id: c for c in s.execute(select(PolicyChunk).where(PolicyChunk.id.in_(chunk_ids))).scalars()} \
        if chunk_ids else {}
    rules = rule_statuses(s, case_id, rounds) if rounds else {}
    findings = [{"criterion": c.criterion, "label": CRITERIA.get(c.criterion, c.criterion), "status": c.status,
                 "source": c.source, "gap": c.gap,
                 "disagrees": c.source == "llm" and c.criterion in rules and rules[c.criterion] != c.status,
                 "citations": [{"doc": chunks[i].doc_id, "section": chunks[i].section, "text": chunks[i].text}
                               for i in c.chunk_ids if i in chunks]}
                for c in crits if c.criterion != "CONFLICT"]
    extractions = s.execute(select(Extraction).where(Extraction.case_id == case_id)
                            .order_by(Extraction.id)).scalars().all()
    bundle = latest_bundle(s, case_id)
    return {
        "id": str(case.id), "status": case.status, "order_ref": case.order_ref, "patient_ref": case.patient_ref,
        "service_code": case.service_code, "priority": case.priority, "sla_state": case.sla_state,
        "decision_due_at": case.decision_due_at.isoformat() if case.decision_due_at else None,
        "created_at": case.created_at.isoformat(),
        "answers": answers, "documents": documents, "findings": findings,
        "critic_label": critic_label(s, case_id),
        "conflicts": [c.gap for c in crits if c.criterion == "CONFLICT" and c.gap],
        "injection": [{"source": x.source_ref, "score": x.injection_score, "signals": x.injection_signals,
                       "rejected": x.rejections} for x in extractions if x.injection_score > 0],
        "rejected_facts": [{"source": x.source_ref, **r} for x in extractions for r in (x.rejections or [])],
        "bundle": bundle_summary(bundle) if bundle else None,
        "required_acks": required_acks(s, case_id) if case.status == S.AWAITING_APPROVAL else {},
        "events": [{"from": e.from_status, "to": e.to_status, "event": e.event, "actor": e.actor, "reason": e.reason,
                    "at": e.created_at.isoformat()}
                   for e in s.execute(select(CaseEvent).where(CaseEvent.case_id == case_id)
                                      .order_by(CaseEvent.id)).scalars()],
        "submissions": [{"attempt": x.attempt, "http_status": x.http_status, "review_action": x.review_action,
                         "auth_number": x.auth_number, "claim_response": x.payer_claim_id}
                        for x in s.execute(select(Submission).where(Submission.case_id == case_id)
                                           .order_by(Submission.attempt)).scalars()],
        "inquiries": [{"at": q.created_at.isoformat(), "review_action": q.review_action, "matched": q.matched}
                      for q in s.execute(select(Inquiry).where(Inquiry.case_id == case_id)
                                         .order_by(Inquiry.id)).scalars()],
        "appeal": _appeal(s, case_id),
        "approvals": [{"decision": a.decision, "role": a.approver_role, "bundle_hash": a.bundle_hash,
                       "comments": a.comments, "at": a.created_at.isoformat()}
                      for a in s.execute(select(Approval).where(Approval.case_id == case_id)
                                         .order_by(Approval.created_at)).scalars()],
    }


def _appeal(s: Session, case_id: uuid.UUID) -> dict[str, Any] | None:
    row = s.execute(select(AppealDraftRow).where(AppealDraftRow.case_id == case_id, AppealDraftRow.status == "draft")
                    .order_by(AppealDraftRow.created_at.desc()).limit(1)).scalar()
    if row is None:
        return None
    items = {k: (v if isinstance(v, str) else f"{v['section']}: {v['text']}") for k, v in row.items_json.items()}
    return {"subject": row.draft_json["subject"], "paragraphs": row.draft_json["paragraphs"], "items": items,
            "created_at": row.created_at.isoformat()}


def _segments(text: str, ranges: list[tuple[int, int]]) -> list[tuple[str, bool]]:
    """Split text into (piece, highlighted) runs. Overlapping spans merge."""
    merged: list[list[int]] = []
    for a, b in sorted(r for r in ranges if 0 <= r[0] < r[1] <= len(text)):
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    out, pos = [], 0
    for a, b in merged:
        if a > pos:
            out.append((text[pos:a], False))
        out.append((text[a:b], True))
        pos = b
    if pos < len(text):
        out.append((text[pos:], False))
    return out


def queue(s: Session, limit: int = 200) -> list[dict[str, Any]]:
    """Cases for the console's queue: awaiting a person first, then the rest by recency."""
    rows = s.execute(select(Case).order_by(Case.updated_at.desc()).limit(limit)).scalars().all()
    waiting = {S.AWAITING_APPROVAL: 0, S.ESCALATED: 1}
    rows = sorted(rows, key=lambda c: (waiting.get(c.status, 2), -(c.updated_at.timestamp())))
    return [{"id": str(c.id), "status": c.status, "service_code": c.service_code, "priority": c.priority,
             "order_ref": c.order_ref, "sla_state": c.sla_state,
             "decision_due_at": c.decision_due_at.isoformat(timespec="minutes") if c.decision_due_at else None,
             "updated_at": c.updated_at.isoformat(timespec="minutes")} for c in rows]

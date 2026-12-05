"""Rebuild a case's decisions from the audit log alone, then check them against the database.

HIPAA's audit-control requirement (§164.312(b)) is about being able to answer "who did what, when,
and on what basis" after the fact. This module answers it from `audit_log` only: the status path,
what the payer was asked (CRD) and said, where every submitted answer came from, who approved which
bundle hash, and what was submitted. Then it compares that story with the operational tables. Any
mismatch or missing link is a *gap*. A case is "audit complete" when there are none.

Used by the eval report (metric: audit completeness, target 100%) and by an auditor.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from navigator.db.models import Answer, AuditEntry, Case, PasBundle, Submission
from navigator.db.models import CaseStatus as S


@dataclass
class Reconstruction:
    case_id: uuid.UUID
    path: list[str] = field(default_factory=list)          # statuses, in order, from case.transition rows
    final_status: str | None = None
    crd: str | None = None                                 # what CRD said (pa_needed | no_pa | unknown)
    bundle_hashes: list[str] = field(default_factory=list)  # every bundle built, by output hash
    approvals: list[dict[str, Any]] = field(default_factory=list)
    submitted: list[dict[str, Any]] = field(default_factory=list)
    answer_sources: dict[str, str] = field(default_factory=dict)  # method -> the audit action that explains it
    gaps: list[str] = field(default_factory=list)

    @property
    def complete(self) -> bool:
        return not self.gaps


def reconstruct(s: Session, case_id: uuid.UUID) -> Reconstruction:
    r = Reconstruction(case_id)
    rows = s.execute(select(AuditEntry).where(AuditEntry.case_id == case_id).order_by(AuditEntry.seq)).scalars().all()
    actions = {e.action for e in rows}

    # 1. the status path, from transitions only
    for e in rows:
        if e.action != "case.transition" or not e.decision or "->" not in e.decision:
            continue
        frm, to = e.decision.split("->", 1)
        if r.path and r.path[-1] != frm:
            r.gaps.append(f"transition {frm}->{to} doesn't follow {r.path[-1]}")
        if not r.path:
            r.path.append(frm)
        r.path.append(to)
        if to == S.ESCALATED and not (e.details or {}).get("reason"):
            r.gaps.append("escalation without a recorded reason")
    r.final_status = r.path[-1] if r.path else None

    # 2. what each step decided
    crd = [e for e in rows if e.action == "crd.order_sign"]
    r.crd = crd[-1].decision if crd else None
    r.bundle_hashes = [e.output_hash for e in rows if e.action == "bundle.built" and e.output_hash]
    r.approvals = [{"actor": e.actor, "decision": e.decision, "bundle_hash": e.input_hash,
                    "role": (e.details or {}).get("role")} for e in rows if e.action == "approval.recorded"]
    r.submitted = [{"how": e.action, "review_action": e.decision, "trace": e.input_hash}
                   for e in rows if e.action in ("pas.submitted", "pas.adopted")]
    if "dtr.prepopulated" in actions:
        r.answer_sources["cql"] = "dtr.prepopulated"
    if "answers.mapped" in actions:
        r.answer_sources["llm"] = "answers.mapped"

    # 3. the story must hold together
    if S.REQUIREMENTS_KNOWN in r.path and r.crd is None:
        r.gaps.append("requirements known without a CRD call on record")
    if S.DRAFT_READY in r.path and "criteria.evaluated" not in actions:
        r.gaps.append("draft ready without a criteria evaluation on record")
    if S.AWAITING_APPROVAL in r.path and not r.bundle_hashes:
        r.gaps.append("awaiting approval without a built bundle on record")
    if S.SUBMITTING in r.path:
        approved = [a for a in r.approvals if a["decision"] == "approve"]
        if not approved:
            r.gaps.append("submitted without an approval on record")
        elif approved[-1]["bundle_hash"] not in r.bundle_hashes:
            r.gaps.append("the approval names a bundle hash no bundle.built row produced")
        elif not str(approved[-1]["actor"]).startswith("user:"):
            r.gaps.append(f"approval by {approved[-1]['actor']}, not a person")
        if "pas.submit_attempt" not in actions:
            r.gaps.append("no submit attempt on record")
    if S.SUBMITTED in r.path and not r.submitted:
        r.gaps.append("SUBMITTED without the payer's response on record")
    llm_answers = s.execute(select(Answer.id).where(Answer.case_id == case_id, Answer.method == "llm")).first()
    if llm_answers and not {"answers.mapped", "evidence.extracted"} <= actions:
        r.gaps.append("AI-proposed answers without the extraction and mapping on record")

    # 4. ...and match the operational tables
    case = s.get(Case, case_id)
    if case is None:
        r.gaps.append("no such case")
        return r
    if r.final_status not in (None, case.status):
        r.gaps.append(f"audit says {r.final_status}, the case is {case.status}")
    if r.final_status is None and case.status != S.RECEIVED:
        r.gaps.append(f"case is {case.status} with no transitions on record")
    stored = set(s.execute(select(PasBundle.bundle_hash).where(PasBundle.case_id == case_id)).scalars())
    if stored != set(r.bundle_hashes):
        r.gaps.append("bundles in the database don't match bundle.built rows")
    subs = [x.review_action for x in s.execute(select(Submission).where(
        Submission.case_id == case_id, Submission.review_action.is_not(None))
        .order_by(Submission.created_at)).scalars()]
    if subs != [x["review_action"] for x in r.submitted]:
        r.gaps.append(f"payer responses {subs} don't match the audit's {[x['review_action'] for x in r.submitted]}")
    return r

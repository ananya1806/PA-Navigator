"""Payer decision deadlines (plan §5.5).

A submitted request gets `decision_due_at` = submission + 72 h (expedited) or 7 days (standard), the
CMS-0057-F payer timeframes. The sweep, run by the worker, marks a case `at_risk` at 75% of that
window and, at 100%, `breached` and escalates it to a person to follow up with the payer. A payer
that answers in time never trips either.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from navigator.audit.chain import AuditRecord, append
from navigator.db.models import Case, CaseEvent
from navigator.db.models import CaseStatus as S
from navigator.workflow.transitions import transition

ACTOR = "service:sla"
WATCHED = (S.SUBMITTED, S.PENDED)
AT_RISK = 0.75


def window(priority: str) -> timedelta:
    return timedelta(hours=72) if priority == "expedited" else timedelta(days=7)


def due_from(submitted_at: datetime, priority: str) -> datetime:
    return submitted_at + window(priority)


def sweep(factory: sessionmaker[Session], now: datetime) -> dict[str, int]:
    out = {"at_risk": 0, "breached": 0}
    with factory() as s, s.begin():
        cases = s.execute(select(Case).where(Case.status.in_(WATCHED), Case.decision_due_at.is_not(None),
                                             (Case.sla_state.is_(None)) | (Case.sla_state != "breached"))
                          .with_for_update(skip_locked=True)).scalars().all()
        for c in cases:
            assert c.decision_due_at is not None
            w = window(c.priority)
            used = 1 - (c.decision_due_at - now) / w
            if used >= 1:
                c.sla_state = "breached"
                append(s, AuditRecord(actor=ACTOR, action="sla.breached", case_id=c.id, decision=c.status,
                                      details={"due": c.decision_due_at.isoformat()}))
                transition(s, c.id, c.status, S.ESCALATED, ACTOR,
                           f"payer decision overdue since {c.decision_due_at.isoformat(timespec='minutes')} "
                           "(SLA breached): follow up with the payer", event="escalated")
                out["breached"] += 1
            elif used >= AT_RISK and c.sla_state is None:
                c.sla_state = "at_risk"
                s.add(CaseEvent(case_id=c.id, from_status=c.status, to_status=c.status, event="sla_at_risk",
                                actor=ACTOR, reason=f"{used:.0%} of the payer's window used; decision due "
                                                    f"{c.decision_due_at.isoformat(timespec='minutes')}"))
                append(s, AuditRecord(actor=ACTOR, action="sla.at_risk", case_id=c.id, decision=c.status,
                                      details={"due": c.decision_due_at.isoformat(), "used": round(used, 3)}))
                out["at_risk"] += 1
    return out

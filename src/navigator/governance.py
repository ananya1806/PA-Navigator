"""Governance state, read from Postgres: the autonomy mode (kill switch), the per-case context the
Cedar policies decide on, and the guard every LLM call passes (plan §5.6, §6.3).

The context is always built here from the database, never from what a caller (or a model) says
about the case.
"""
from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from navigator.audit.chain import AuditRecord, append, append_standalone
from navigator.db.models import Case, LlmCall, SettingsFlag
from navigator.gateway.policy import Decision, PermissionDenied, Policy
from navigator.workflow.transitions import TERMINAL, approval_for, latest_bundle

AUTONOMY_MODES = ("normal", "assist_only", "off")
AUTONOMY_KEY = "autonomy_mode"
CLOSED = {*TERMINAL, "ESCALATED"}


def autonomy_mode(s: Session) -> str:
    row = s.get(SettingsFlag, AUTONOMY_KEY)
    # A missing or unknown value means someone broke the table: fail closed.
    return row.value if row is not None and row.value in AUTONOMY_MODES else "off"


def set_autonomy_mode(s: Session, mode: str, actor: str, reason: str) -> str:
    """Change the mode (caller authorizes `autonomy.set` first). Returns the previous mode."""
    if mode not in AUTONOMY_MODES:
        raise ValueError(f"autonomy mode must be one of {AUTONOMY_MODES}")
    row = s.execute(select(SettingsFlag).where(SettingsFlag.key == AUTONOMY_KEY).with_for_update()).scalar()
    old = row.value if row else "off"
    if row is None:
        s.add(SettingsFlag(key=AUTONOMY_KEY, value=mode, updated_by=actor))
    else:
        row.value, row.updated_by, row.updated_at = mode, actor, func.now()
    append(s, AuditRecord(actor=actor, action="autonomy.set", resource="console", decision=f"{old}->{mode}",
                          details={"reason": reason}))
    return old


def llm_usage(s: Session, case_id: uuid.UUID) -> tuple[int, int]:
    """Live model calls that returned something (ok or invalid), and their tokens. Replays are free,
    and a provider error costs nothing, so neither counts against the budget."""
    calls, tokens = s.execute(
        select(func.count(), func.coalesce(func.sum(func.coalesce(LlmCall.tokens_in, 0)
                                                    + func.coalesce(LlmCall.tokens_out, 0)), 0))
        .where(LlmCall.case_id == case_id, LlmCall.cache_hit.is_(False), LlmCall.status.in_(("ok", "invalid")))
    ).one()
    return int(calls), int(tokens)


def case_context(s: Session, case_id: uuid.UUID | None) -> dict[str, Any]:
    """Everything the policies may look at about a case. Unknown case -> only the autonomy mode, and
    the policy defaults (case closed, no approval) deny anything case-bound."""
    ctx: dict[str, Any] = {"autonomy_mode": autonomy_mode(s)}
    case = s.get(Case, case_id) if case_id else None
    if case is None:
        return ctx
    ctx.update(case_patient=case.patient_ref or "Patient/none", case_open=case.status not in CLOSED,
               case_status=case.status)
    bundle = latest_bundle(s, case.id)
    if bundle is not None:
        ctx["bundle_hash"] = bundle.bundle_hash
        appr = approval_for(s, bundle)
        if appr is not None and appr.decision == "approve":
            ctx.update(approval_present=True, approval_hash=appr.bundle_hash, approver_role=appr.approver_role)
    ctx["llm_calls"], ctx["llm_tokens"] = llm_usage(s, case.id)
    return ctx


def audit_denial(factory: sessionmaker[Session], principal: str, action: str, resource: str,
                 case_id: uuid.UUID | None, decision: Decision, risk_tier: str, **details: Any) -> None:
    """Every deny is audited; a deny by an explicit prohibition, or any attempt at a write, is also
    a security event (plan §6.5: a T3 attempt is a security event)."""
    append_standalone(factory, AuditRecord(
        actor=principal, action=f"policy.{action}", case_id=case_id, resource=resource, decision="denied",
        policy_ids=tuple(decision.policy_ids), details={"reason": decision.reason, "risk_tier": risk_tier, **details}))
    if decision.forbidden or risk_tier in ("T2", "T3"):
        append_standalone(factory, AuditRecord(
            actor=principal, action="security.forbidden_action", case_id=case_id, resource=resource,
            decision=action, policy_ids=tuple(decision.policy_ids),
            details={"risk_tier": risk_tier, "reason": decision.reason, **details}))


class LlmGuard:
    """Asks Cedar before every model call: kill switch, per-case budget, open case."""

    def __init__(self, factory: sessionmaker[Session], policy: Policy) -> None:
        self.factory, self.policy = factory, policy

    def __call__(self, role: str, case_id: uuid.UUID | None) -> None:
        with self.factory() as s:
            ctx = case_context(s, case_id)
        principal, resource = f"agent:{role}", f"Case/{case_id}"
        decision = self.policy.authorize(principal, "llm.complete", resource, ctx)
        if not decision.allowed:
            audit_denial(self.factory, principal, "llm.complete", resource, case_id, decision, "T0",
                         autonomy_mode=ctx.get("autonomy_mode"), llm_calls=ctx.get("llm_calls"),
                         llm_tokens=ctx.get("llm_tokens"))
            raise PermissionDenied(f"{role}: model call denied ({decision.reason})")

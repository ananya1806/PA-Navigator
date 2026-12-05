"""Tool registry + gateway.

Every agent tool call goes through `ToolGateway.call`, which:
1. rejects unknown tools;
2. asks Cedar, with the principal, the tool name as the action, and a case context read from
   Postgres (never from the arguments). This happens before the arguments are even parsed, so a
   forbidden call is refused by policy whatever it carries;
3. validates arguments against the tool's schema (extra fields forbidden);
4. injects scope from the case (patient, case id): an agent never names the patient, so it cannot
   ask about another one, whatever its prompt says;
5. filters results to that scope again (defence in depth);
6. writes an audit row with input/output hashes and the policy decision. A denied write is also a
   security event.

Write tools are registered too (risk tiers T2/T3), so an attempt reaches the policy engine and is
recorded as what it is. Their bodies never run here: the gateway holds no payer credential, and the
only submit path is the Commit Service process, which asks Cedar itself.
"""
from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from opentelemetry import trace
from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy.orm import Session, sessionmaker

from navigator.audit.chain import AuditRecord, append_standalone
from navigator.errors import InvariantViolation, PermanentError
from navigator.fhir.canonical import content_hash
from navigator.fhir.client import FhirClient
from navigator.gateway.policy import PermissionDenied, Policy
from navigator.telemetry import set_attrs, span

__all__ = ["DEFAULT_TOOLS", "PermissionDenied", "Scope", "Tool", "ToolGateway"]


@dataclass(frozen=True)
class Scope:
    case_id: uuid.UUID
    patient_ref: str


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class SearchPatientData(_Args):
    resource_type: Literal["Observation", "Condition", "DocumentReference", "Procedure", "MedicationRequest"]
    code: str | None = None          # token, e.g. "http://loinc.org|29463-7"
    sort: Literal["-date", "date"] | None = None
    count: int = 20


class ReadResource(_Args):
    reference: str


class WriteArgs(_Args):
    """Write tools take free-form arguments: they are refused by policy before these are read."""
    model_config = ConfigDict(extra="allow", frozen=True)


@dataclass(frozen=True)
class Tool:
    name: str            # also the Cedar action
    args: type[_Args]
    run: Callable[[FhirClient, Scope, Any], Any]
    risk_tier: str = "T0"  # T0 read · T2 needs a hash-bound approval · T3 prohibited (plan §6.5)
    resource: Literal["patient", "case"] = "patient"


def _belongs_to(resource: dict[str, Any], patient_ref: str) -> bool:
    if f"{resource.get('resourceType')}/{resource.get('id')}" == patient_ref:
        return True
    for key in ("subject", "patient", "beneficiary"):
        if (resource.get(key) or {}).get("reference") == patient_ref:
            return True
    return False


def _search(ehr: FhirClient, scope: Scope, a: SearchPatientData) -> list[dict[str, Any]]:
    params = {"patient": scope.patient_ref, "_count": str(min(a.count, 50))}
    if a.code:
        params["code"] = a.code
    if a.sort:
        params["_sort"] = a.sort
    found = ehr.search(a.resource_type, params, max_pages=1)
    return [r for r in found if _belongs_to(r, scope.patient_ref)][: a.count]


def _read(ehr: FhirClient, scope: Scope, a: ReadResource) -> dict[str, Any]:
    res = ehr.read_ref(a.reference)
    if not _belongs_to(res, scope.patient_ref):
        raise PermissionDenied(f"{a.reference} is outside this case's patient scope")
    return res


def _never(ehr: FhirClient, scope: Scope, a: Any) -> Any:
    raise InvariantViolation("write tools never run in the Tool Gateway; a policy permitted one (check policies/)")


DEFAULT_TOOLS = {t.name: t for t in (
    Tool("fhir.search_patient_data", SearchPatientData, _search),
    Tool("fhir.read", ReadResource, _read),
    Tool("pas.submit", WriteArgs, _never, "T2", "case"),
    *(Tool(n, WriteArgs, _never, "T3", "case")
      for n in ("ehr.write", "order.modify", "request.withdraw", "sign")),
)}


class ToolGateway:
    def __init__(self, ehr: FhirClient, policy: Policy, factory: sessionmaker[Session],
                 tools: dict[str, Tool] | None = None) -> None:
        self.ehr = ehr
        self.policy = policy
        self.factory = factory
        self.tools = tools or DEFAULT_TOOLS

    def call(self, principal: str, scope: Scope, name: str, raw_args: dict[str, Any]) -> Any:
        with span("tool.call", **{"tool.name": name, "principal": principal, "case.id": str(scope.case_id)}):
            return self._call(principal, scope, name, raw_args)

    def _call(self, principal: str, scope: Scope, name: str, raw_args: dict[str, Any]) -> Any:
        from navigator.governance import case_context  # governance imports the workflow; keep this lazy

        tool = self.tools.get(name)
        if tool is None:
            self._audit(principal, scope, name, raw_args, None, "denied", [], "unknown tool")
            raise PermissionDenied(f"unknown tool {name!r}")
        with self.factory() as s:
            ctx = case_context(s, scope.case_id)
        if ctx.get("case_patient", scope.patient_ref) != scope.patient_ref:
            raise InvariantViolation(f"scope says {scope.patient_ref}, the case says {ctx['case_patient']}")
        resource = scope.patient_ref if tool.resource == "patient" else f"Case/{scope.case_id}"
        decision = self.policy.authorize(principal, name, resource, ctx)
        set_attrs(trace.get_current_span(), **{"policy.decision": "allow" if decision.allowed else "deny",
                                               "policy.ids": decision.policy_ids, "tool.risk_tier": tool.risk_tier})
        if not decision.allowed:
            self._audit(principal, scope, name, raw_args, None, "denied", decision.policy_ids, decision.reason,
                        tool.risk_tier)
            if decision.forbidden or tool.risk_tier != "T0":
                append_standalone(self.factory, AuditRecord(
                    actor=principal, action="security.forbidden_action", case_id=scope.case_id, resource=resource,
                    decision=name, policy_ids=tuple(decision.policy_ids), input_hash=content_hash(raw_args),
                    details={"risk_tier": tool.risk_tier, "reason": decision.reason}))
            raise PermissionDenied(f"{principal} may not call {name}: {decision.reason}")
        try:
            args = tool.args.model_validate(raw_args)
        except ValidationError as e:
            self._audit(principal, scope, name, raw_args, None, "invalid", decision.policy_ids, str(e)[:500])
            raise PermanentError(f"invalid arguments for {name}: {e}") from e
        out = tool.run(self.ehr, scope, args)
        self._audit(principal, scope, name, args.model_dump(), out, "allowed", decision.policy_ids)
        return out

    def _audit(self, principal: str, scope: Scope, name: str, args: Any, out: Any, decision: str,
               policy_ids: list[str], reason: str | None = None, risk_tier: str | None = None) -> None:
        details = {k: v for k, v in (("reason", reason), ("risk_tier", risk_tier)) if v}
        append_standalone(self.factory, AuditRecord(
            actor=principal, action=f"tool.{name}", case_id=scope.case_id, resource=scope.patient_ref,
            decision=decision, policy_ids=tuple(policy_ids), input_hash=content_hash(args),
            output_hash=content_hash(out) if out is not None else None, details=details))

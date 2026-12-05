"""Authorization: Cedar policies (`policies/*.cedar`) evaluated with cedarpy (ADR 0003).

One engine decides for every kind of caller: LLM roles calling tools or models, deterministic
services (the Commit Service's submit), and people in the console. Principals are written as
`agent:<role>`, `service:<name>` or `user:<sub>`; resources as `Patient/<id>`, `Case/<uuid>`,
`policy:corpus` or `console`.

Fail closed: a request that doesn't validate against the schema, a policy file that doesn't parse,
or an evaluation error is a deny. Decisions carry the `@id` of every policy that determined them,
and the callers write those ids to the audit log.
"""
from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Protocol

import cedarpy

from navigator.errors import PermanentError

DEFAULT_POLICY_DIR = Path(__file__).resolve().parents[3] / "policies"
AGENT_ROLE = "llm_agent"
SERVICE_ROLE = "service"
HUMAN_ROLES = ("clinician", "pa_coordinator", "admin", "auditor")

# Context fields the schema requires. Callers give what they know; the rest are safe defaults
# (no approval, case closed, autonomy off), so a forgotten field can only ever narrow access.
CONTEXT_DEFAULTS: dict[str, Any] = {
    "case_patient": "Patient/none", "case_open": False, "case_status": "", "autonomy_mode": "off",
    "approval_present": False, "approval_hash": "", "bundle_hash": "", "approver_role": "",
    "llm_calls": 0, "llm_tokens": 0,
}


class PermissionDenied(PermanentError):
    """A policy said no. Never retried; the caller escalates or reports it."""


@dataclass(frozen=True)
class Decision:
    allowed: bool
    policy_ids: list[str]
    reason: str = ""

    @property
    def forbidden(self) -> bool:
        """Denied by an explicit prohibition (not just the absence of a permit)."""
        return not self.allowed and any(p.startswith("forbid.") for p in self.policy_ids)


class Policy(Protocol):
    def authorize(self, principal: str, action: str, resource: str, context: dict[str, Any],
                  roles: Iterable[str] = ()) -> Decision: ...


_POLICY_START = re.compile(r"^\s*(permit|forbid)\s*\(", re.MULTILINE)
_ID = re.compile(r'^\s*@id\("([a-z0-9.\-]+)"\)\s*$', re.MULTILINE)


def load_policy_text(policy_dir: Path) -> tuple[str, list[str], str]:
    """Concatenate `*.cedar` (sorted) and return (policies, ids in order, schema).

    cedarpy names policies policy0, policy1, ... in text order and ignores annotations, so every
    policy must carry an `@id("...")` and we map positions to ids ourselves."""
    texts, ids = [], []
    for path in sorted(policy_dir.glob("*.cedar")):
        text = path.read_text()
        found = _ID.findall(text)
        if len(found) != len(_POLICY_START.findall(text)):
            raise ValueError(f"{path.name}: every policy needs exactly one @id(\"...\") annotation")
        texts.append(text)
        ids += found
    if len(set(ids)) != len(ids):
        raise ValueError(f"duplicate policy ids: {sorted({i for i in ids if ids.count(i) > 1})}")
    return "\n".join(texts), ids, (policy_dir / "schema.cedarschema").read_text()


def _entity(ref: str) -> dict[str, str]:
    if ref.startswith("Patient/"):
        return {"type": "Patient", "id": ref}
    if ref.startswith("Case/"):
        return {"type": "Case", "id": ref.removeprefix("Case/")}
    if ref == "policy:corpus":
        return {"type": "PolicyCorpus", "id": "public"}
    if ref == "console":
        return {"type": "Console", "id": "console"}
    raise ValueError(f"unknown resource {ref!r}")


def _principal(principal: str, roles: Iterable[str]) -> tuple[dict[str, str], list[dict[str, Any]]]:
    kind, _, name = principal.partition(":")
    if not name:
        raise ValueError(f"principal must be kind:name, got {principal!r}")
    if kind == "agent":
        uid, parents = {"type": "Agent", "id": name}, [AGENT_ROLE]
    elif kind == "service":
        uid, parents = {"type": "Service", "id": name}, [SERVICE_ROLE]
    elif kind == "user":
        # Only roles we know: a token claiming "llm_agent" or "service" must not gain those grants.
        uid, parents = {"type": "User", "id": name}, [r for r in roles if r in HUMAN_ROLES]
    else:
        raise ValueError(f"unknown principal kind {kind!r}")
    entities = [{"uid": uid, "attrs": {}, "parents": [{"type": "Role", "id": r} for r in parents]}]
    entities += [{"uid": {"type": "Role", "id": r}, "attrs": {}, "parents": []} for r in parents]
    return uid, entities


class CedarPolicy:
    def __init__(self, policy_dir: Path | None = None) -> None:
        text, self.ids, schema = load_policy_text(policy_dir or DEFAULT_POLICY_DIR)
        self.schema = cedarpy.Schema.from_str(schema)
        result = cedarpy.validate_policies(text, self.schema)
        if not result.validation_passed:
            raise ValueError(f"policies don't validate against the schema: {result.errors}")
        self.policies = cedarpy.PolicySet.from_str(text)

    def _name(self, positional: str) -> str:
        n = positional.removeprefix("policy")
        return self.ids[int(n)] if n.isdigit() and int(n) < len(self.ids) else positional

    def authorize(self, principal: str, action: str, resource: str, context: dict[str, Any],
                  roles: Iterable[str] = ()) -> Decision:
        try:
            uid, entities = _principal(principal, roles)
            ctx = {**CONTEXT_DEFAULTS, **{k: v for k, v in context.items() if k in CONTEXT_DEFAULTS}}
            ctx["case_patient"] = {"__entity": _entity(str(ctx["case_patient"]))}
            request = {"principal": uid, "action": {"type": "Action", "id": action},
                       "resource": _entity(resource), "context": ctx}
            result = cedarpy.is_authorized(request, self.policies, entities, self.schema)
        except Exception as e:  # malformed request: deny, never raise past the gateway
            return Decision(False, ["engine.invalid-request"], f"{type(e).__name__}: {e}"[:300])
        ids = [self._name(p) for p in result.diagnostics.reasons]
        if result.diagnostics.errors:
            return Decision(False, ids or ["engine.error"], "; ".join(map(str, result.diagnostics.errors))[:300])
        if result.allowed:
            return Decision(True, ids)
        return Decision(False, ids or ["default-deny"],
                        "forbidden by " + ", ".join(ids) if ids else "no policy permits this")


@lru_cache
def default_policy() -> CedarPolicy:
    """The repository's policy set, parsed and validated once per process."""
    return CedarPolicy()


def require(policy: Policy, principal: str, action: str, resource: str, context: dict[str, Any],
            roles: Iterable[str] = ()) -> Decision:
    """authorize() that raises PermissionDenied on a deny."""
    d = policy.authorize(principal, action, resource, context, roles)
    if not d.allowed:
        raise PermissionDenied(f"{principal} may not {action} on {resource}: {d.reason}")
    return d

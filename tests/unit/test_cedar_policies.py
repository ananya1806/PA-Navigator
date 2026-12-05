"""Per-policy tests for policies/*.cedar: every policy has allow and deny cases, and the decision must
name the policy that made it. A new policy without a case here fails `test_every_policy_is_tested`."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from navigator.gateway.policy import CedarPolicy, load_policy_text

POLICY = CedarPolicy()
OPEN = {"case_patient": "Patient/p1", "case_open": True, "case_status": "DOCS_IN_PROGRESS",
        "autonomy_mode": "normal"}
APPROVED = {**OPEN, "case_status": "SUBMITTING", "approval_present": True, "approval_hash": "h1",
            "bundle_hash": "h1", "approver_role": "clinician"}
CASE = "Case/0b9c2a4e-5f3d-4b8e-9c71-2f6a8d1e3b50"

# (principal, roles, action, resource, context, allowed, policy that decides)
CASES: list[tuple[str, tuple[str, ...], str, str, dict[str, Any], bool, str]] = [
    # agents.fhir-read-case-patient
    ("agent:answer_mapper", (), "fhir.read", "Patient/p1", OPEN, True, "agents.fhir-read-case-patient"),
    ("agent:answer_mapper", (), "fhir.search_patient_data", "Patient/p1", OPEN, True,
     "agents.fhir-read-case-patient"),
    ("agent:answer_mapper", (), "fhir.read", "Patient/p2", OPEN, False, "default-deny"),
    ("agent:answer_mapper", (), "fhir.read", "Patient/p1", {**OPEN, "case_open": False}, False, "default-deny"),
    # agents.policy-search
    ("agent:policy_critic", (), "policy.search", "policy:corpus", OPEN, True, "agents.policy-search"),
    ("agent:policy_critic", (), "policy.search", "policy:corpus", {**OPEN, "case_open": False}, False,
     "default-deny"),
    # agents.llm-complete
    ("agent:quarantined_extractor", (), "llm.complete", CASE, OPEN, True, "agents.llm-complete"),
    ("agent:quarantined_extractor", (), "llm.complete", CASE, {**OPEN, "case_open": False}, False, "default-deny"),
    # forbid.llm-budget
    ("agent:answer_mapper", (), "llm.complete", CASE, {**OPEN, "llm_calls": 24, "llm_tokens": 59_999}, True,
     "agents.llm-complete"),
    ("agent:answer_mapper", (), "llm.complete", CASE, {**OPEN, "llm_calls": 25}, False, "forbid.llm-budget"),
    ("agent:answer_mapper", (), "llm.complete", CASE, {**OPEN, "llm_tokens": 60_000}, False, "forbid.llm-budget"),
    # forbid.autonomy-off (the kill switch)
    ("agent:answer_mapper", (), "llm.complete", CASE, {**OPEN, "autonomy_mode": "off"}, False,
     "forbid.autonomy-off"),
    ("agent:answer_mapper", (), "llm.complete", CASE, {**OPEN, "autonomy_mode": "assist_only"}, True,
     "agents.llm-complete"),
    ("service:commit", (), "pas.submit", CASE, {**APPROVED, "autonomy_mode": "off"}, False, "forbid.autonomy-off"),
    # forbid.agents-write: the Phase 4 exit case. An LLM role "submitting", even with a valid approval.
    ("agent:answer_mapper", (), "pas.submit", CASE, APPROVED, False, "forbid.agents-write"),
    ("agent:quarantined_extractor", (), "ehr.write", CASE, OPEN, False, "forbid.agents-write"),
    # services.commit-submit-approved
    ("service:commit", (), "pas.submit", CASE, APPROVED, True, "services.commit-submit-approved"),
    ("service:commit", (), "pas.submit", CASE, {**APPROVED, "approval_hash": "h0"}, False, "default-deny"),
    ("service:commit", (), "pas.submit", CASE, {**APPROVED, "approval_present": False}, False, "default-deny"),
    ("service:commit", (), "pas.submit", CASE, {**APPROVED, "approver_role": "admin"}, False, "default-deny"),
    ("service:workflow", (), "pas.submit", CASE, APPROVED, False, "default-deny"),
    ("user:dr.lee", ("clinician",), "pas.submit", CASE, APPROVED, False, "default-deny"),
    # forbid.t3-actions: nobody, whatever else is permitted
    ("service:workflow", (), "ehr.write", CASE, OPEN, False, "forbid.t3-actions"),
    ("user:ada", ("admin",), "request.withdraw", CASE, OPEN, False, "forbid.t3-actions"),
    ("service:commit", (), "sign", CASE, APPROVED, False, "forbid.t3-actions"),
    ("service:commit", (), "order.modify", CASE, APPROVED, False, "forbid.t3-actions"),
    # services.workflow-fhir-read / policy search
    ("service:workflow", (), "fhir.read", "Patient/p1", OPEN, True, "services.workflow-fhir-read"),
    ("service:workflow", (), "fhir.read", "Patient/p2", OPEN, False, "default-deny"),
    ("service:workflow", (), "policy.search", "policy:corpus", OPEN, True, "services.workflow-policy-search"),
    ("service:commit", (), "policy.search", "policy:corpus", OPEN, False, "default-deny"),
    # humans.view-queue / view-case
    ("user:dr.lee", ("clinician",), "queue.view", "console", {}, True, "humans.view-queue"),
    ("user:aud", ("auditor",), "case.view", CASE, OPEN, True, "humans.view-case"),
    ("user:nobody", (), "case.view", CASE, OPEN, False, "default-deny"),
    ("user:nobody", ("some_other_role",), "queue.view", "console", {}, False, "default-deny"),
    # humans.reviewers-decide: separation of duties
    ("user:dr.lee", ("clinician",), "case.decide", CASE, OPEN, True, "humans.reviewers-decide"),
    ("user:pat", ("pa_coordinator",), "case.decide", CASE, OPEN, True, "humans.reviewers-decide"),
    ("user:ada", ("admin",), "case.decide", CASE, OPEN, False, "default-deny"),
    ("user:aud", ("auditor",), "case.decide", CASE, OPEN, False, "default-deny"),
    # A token can't smuggle in a non-human role.
    ("user:mallory", ("llm_agent", "service"), "fhir.read", "Patient/p1", OPEN, False, "engine.error"),
    # humans.audit-view
    ("user:aud", ("auditor",), "audit.view", "console", {}, True, "humans.audit-view"),
    ("user:dr.lee", ("clinician",), "audit.view", "console", {}, False, "default-deny"),
    # humans.admin-autonomy
    ("user:ada", ("admin",), "autonomy.set", "console", {}, True, "humans.admin-autonomy"),
    ("user:dr.lee", ("clinician",), "autonomy.set", "console", {}, False, "default-deny"),
    # Schema: an agent can't even ask for a human action.
    ("agent:answer_mapper", (), "case.decide", CASE, OPEN, False, "engine.error"),
]


@pytest.mark.parametrize(("principal", "roles", "action", "resource", "ctx", "allowed", "decider"), CASES,
                         ids=[f"{c[0]}-{c[2]}-{c[6]}-{'allow' if c[5] else 'deny'}-{i}" for i, c in enumerate(CASES)])
def test_policy(principal: str, roles: tuple[str, ...], action: str, resource: str, ctx: dict[str, Any],
                allowed: bool, decider: str) -> None:
    d = POLICY.authorize(principal, action, resource, ctx, roles)
    assert d.allowed is allowed, d
    assert decider in d.policy_ids, d


def test_every_policy_is_tested() -> None:
    _, ids, _ = load_policy_text(Path(__file__).resolve().parents[2] / "policies")
    allowed = {c[6] for c in CASES if c[5]}
    decided = {c[6] for c in CASES}
    for pid in ids:
        assert pid in decided, f"policy {pid} has no test case"
        if pid.startswith("forbid."):
            assert pid not in allowed
        else:
            assert pid in allowed, f"permit {pid} has no allow case"


def test_unknown_principal_and_resource_fail_closed() -> None:
    assert POLICY.authorize("robot:x", "fhir.read", "Patient/p1", OPEN).policy_ids == ["engine.invalid-request"]
    assert not POLICY.authorize("agent:x", "fhir.read", "Device/1", OPEN).allowed


def test_missing_context_fields_narrow_access() -> None:
    # No context at all: case closed, autonomy off -> the default deny / kill switch, never an allow.
    assert not POLICY.authorize("agent:answer_mapper", "fhir.read", "Patient/p1", {}).allowed
    assert not POLICY.authorize("agent:answer_mapper", "llm.complete", CASE, {"case_open": True}).allowed


def test_policy_files_need_ids(tmp_path: Path) -> None:
    (tmp_path / "schema.cedarschema").write_text("entity A;")
    (tmp_path / "x.cedar").write_text("permit (principal, action, resource);")
    with pytest.raises(ValueError, match="@id"):
        load_policy_text(tmp_path)

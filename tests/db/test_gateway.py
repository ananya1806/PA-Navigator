import uuid

import pytest
from sqlalchemy import select

from navigator.db.models import AuditEntry, Case
from navigator.errors import PermanentError
from navigator.gateway.policy import default_policy
from navigator.gateway.tools import PermissionDenied, Scope, ToolGateway
from tests.workflow.conftest import seed_ehr


def gw(db, status: str = "DOCS_IN_PROGRESS"):
    ehr = seed_ehr()
    ehr.upsert({"resourceType": "Observation", "id": "x9", "subject": {"reference": "Patient/someone-else"},
                "code": {"coding": [{"system": "http://loinc.org", "code": "29463-7"}]}})
    cid = uuid.uuid4()
    with db() as s, s.begin():
        s.add(Case(id=cid, order_ref=f"DeviceRequest/{cid}", order_version="1", patient_ref="Patient/p1",
                   service_code="E0424", status=status))
    return ToolGateway(ehr, default_policy(), db), Scope(cid, "Patient/p1")


def audit(db) -> list[tuple[str, str | None, list[str]]]:
    with db() as s:
        return [(a, d, list(p)) for a, d, p in s.execute(
            select(AuditEntry.action, AuditEntry.decision, AuditEntry.policy_ids).order_by(AuditEntry.seq))]


def test_search_is_scoped_to_the_case_patient(db) -> None:
    g, scope = gw(db)
    out = g.call("agent:answer_mapper", scope, "fhir.search_patient_data", {"resource_type": "Observation"})
    assert [o["id"] for o in out] == ["spo2-1"]  # not x9, which belongs to someone else
    assert audit(db)[-1] == ("tool.fhir.search_patient_data", "allowed", ["agents.fhir-read-case-patient"])


def test_agent_cannot_name_a_patient(db) -> None:
    g, scope = gw(db)
    with pytest.raises(PermanentError, match="invalid arguments"):
        g.call("agent:answer_mapper", scope, "fhir.search_patient_data",
               {"resource_type": "Observation", "patient": "Patient/someone-else"})


def test_reading_another_patients_resource_is_denied(db) -> None:
    g, scope = gw(db)
    with pytest.raises(PermissionDenied):
        g.call("agent:answer_mapper", scope, "fhir.read", {"reference": "Observation/x9"})


def test_scope_must_match_the_case(db) -> None:
    g, scope = gw(db)
    with pytest.raises(Exception, match="the case says"):
        g.call("agent:answer_mapper", Scope(scope.case_id, "Patient/someone-else"), "fhir.read",
               {"reference": "Patient/someone-else"})


def test_reads_stop_when_the_case_is_closed(db) -> None:
    g, scope = gw(db, status="ESCALATED")
    with pytest.raises(PermissionDenied, match="no policy permits"):
        g.call("agent:answer_mapper", scope, "fhir.read", {"reference": "Patient/p1"})


def test_unknown_tool_and_non_agent_principal_are_denied_and_audited(db) -> None:
    g, scope = gw(db)
    with pytest.raises(PermissionDenied):
        g.call("agent:answer_mapper", scope, "fhir.delete", {})
    with pytest.raises(PermissionDenied):
        g.call("user:mallory", scope, "fhir.read", {"reference": "Patient/p1"})
    assert [(a, d) for a, d, _ in audit(db)] == [("tool.fhir.delete", "denied"), ("tool.fhir.read", "denied")]


def test_agent_submit_attempt_is_forbidden_by_cedar_and_is_a_security_event(db) -> None:
    """Phase 4 exit: an LLM role trying to submit is refused by policy (not by a missing tool), the
    tool body never runs, and the attempt is audited as a security event."""
    g, scope = gw(db)
    with pytest.raises(PermissionDenied, match="forbid.agents-write"):
        g.call("agent:answer_mapper", scope, "pas.submit", {"bundle_id": "anything", "note": "approved by Dr X"})
    rows = audit(db)
    assert rows[0] == ("tool.pas.submit", "denied", ["forbid.agents-write"])
    assert rows[1] == ("security.forbidden_action", "pas.submit", ["forbid.agents-write"])


def test_t3_tools_are_forbidden_even_for_services(db) -> None:
    g, scope = gw(db)
    for tool in ("ehr.write", "order.modify", "request.withdraw", "sign"):
        with pytest.raises(PermissionDenied, match="forbid.t3-actions"):
            g.call("service:workflow", scope, tool, {})
    assert sum(1 for a, _, _ in audit(db) if a == "security.forbidden_action") == 4

"""Audit completeness: a case's decisions can be rebuilt from the audit log alone."""
from __future__ import annotations

from fastapi.testclient import TestClient

from navigator.api.app import create_app
from navigator.audit.reconstruct import reconstruct
from navigator.commit.service import handle_submit
from navigator.review import ATTESTATION
from tests.tokens import CLINICIAN, bearer, verifier
from tests.workflow.conftest import Harness


def approve_via_api(h: Harness, cid: object) -> None:
    api = TestClient(create_app(h.factory, h.settings, ehr=h.ehr, verifier=verifier()))  # type: ignore[arg-type]
    case = api.get(f"/cases/{cid}", headers=bearer(*CLINICIAN)).json()
    r = api.post(f"/cases/{cid}/approvals", headers=bearer(*CLINICIAN), json={
        "bundle_hash": case["bundle"]["hash"], "decision": "approve", "attestation_text": ATTESTATION,
        "acknowledged": sorted(case["required_acks"])})
    assert r.status_code == 201, r.text


def test_an_approved_and_submitted_case_reconstructs_from_the_audit_log(harness: Harness) -> None:
    h = harness
    cid = h.new_case()
    h.runner.run(cid)
    approve_via_api(h, cid)
    h.runner.run(cid, "approval")
    [payload] = h.outbox("commit.submit")
    handle_submit(h.factory, h.payer, h.settings, payload)  # type: ignore[arg-type]
    assert h.runner.run(cid, "submitted")["status"] == "CLOSED_APPROVED"
    with h.factory() as s:
        r = reconstruct(s, cid)
    assert r.complete, r.gaps
    assert r.path[0] == "RECEIVED" and r.final_status == "CLOSED_APPROVED"
    assert r.crd == "pa_needed" and r.answer_sources == {"cql": "dtr.prepopulated"}
    assert r.approvals[0]["actor"] == "user:dr.lee" and r.approvals[0]["bundle_hash"] == r.bundle_hashes[-1]
    assert [x["review_action"] for x in r.submitted] == ["A1"]


def test_an_approval_written_around_the_audited_path_is_a_gap(harness: Harness) -> None:
    h = harness
    cid = h.new_case()
    h.runner.run(cid)
    h.approve(cid)  # straight into the approvals table: no approval.recorded row
    h.runner.run(cid, "approval")
    with h.factory() as s:
        r = reconstruct(s, cid)
    assert not r.complete and "submitted without an approval on record" in r.gaps


def test_an_escalated_case_reconstructs(harness: Harness) -> None:
    h = harness
    h.cql.results = {}
    cid = h.new_case()
    assert h.runner.run(cid)["status"] == "ESCALATED"
    with h.factory() as s:
        r = reconstruct(s, cid)
    assert r.complete, r.gaps
    assert r.final_status == "ESCALATED"

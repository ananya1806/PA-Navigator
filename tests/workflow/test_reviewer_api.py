"""The reviewer API: identity from the token, Cedar on every action, approvals bound to the bundle hash,
and flagged items acknowledged one by one."""
from __future__ import annotations

from fastapi.testclient import TestClient
from sqlalchemy import select

from navigator.api.app import create_app
from navigator.db.models import Approval, AuditEntry
from navigator.review import ATTESTATION
from tests.tokens import ADMIN, AUDITOR, CLINICIAN, COORDINATOR, SUBS, bearer, verifier
from tests.workflow.conftest import CQL_RESULTS, Harness, answer, fact, note

REST_SPO2 = fact("spo2_percent", "Resting SpO2 86% on room air", number=86, context="rest", oxygen="room_air",
                 when="[DATE-11d]")


def client(h: Harness) -> TestClient:
    return TestClient(create_app(h.factory, h.settings, ehr=h.ehr, verifier=verifier()))  # type: ignore[arg-type]


def body(bundle_hash: str, decision: str = "approve", **kw: object) -> dict:
    return {"bundle_hash": bundle_hash, "decision": decision, "attestation_text": ATTESTATION, **kw}


def test_approval_flow_over_http(harness: Harness) -> None:
    h = harness
    api = client(h)
    cid = h.new_case()
    h.runner.run(cid)
    doc = bearer(*CLINICIAN)

    assert api.get(f"/cases/{cid}").status_code == 401
    assert api.get(f"/cases/{cid}", headers={"Authorization": "Bearer nonsense"}).status_code == 401
    case = api.get(f"/cases/{cid}", headers=doc).json()
    assert case["status"] == "AWAITING_APPROVAL" and case["bundle"]["validation"]["ok"]
    assert case["bundle"]["resource_count"] >= 8 and "QuestionnaireResponse" in case["bundle"]["resource_types"]
    needed = sorted(case["required_acks"])

    stale = api.post(f"/cases/{cid}/approvals", json=body("a" * 64, acknowledged=needed), headers=doc)
    assert stale.status_code == 409 and "changed" in stale.json()["detail"]
    h_ = case["bundle"]["hash"]
    extra = api.post(f"/cases/{cid}/approvals", json={**body(h_), "approver_sub": "someone-else"}, headers=doc)
    assert extra.status_code == 422  # identity can't be supplied in the body any more
    no_attest = api.post(f"/cases/{cid}/approvals", json=body(h_, attestation_text="ok", acknowledged=needed),
                         headers=doc)
    assert no_attest.status_code == 422

    ok = api.post(f"/cases/{cid}/approvals", json=body(h_, acknowledged=needed), headers=doc)
    assert ok.status_code == 201, ok.text
    with h.factory() as s:
        appr = s.execute(select(Approval).where(Approval.case_id == cid)).scalar_one()
    assert (appr.approver_sub, appr.approver_role) == (SUBS["dr.lee"], "clinician")  # from the token
    assert h.outbox("case.resume")[-1] == {"case_id": str(cid), "reason": "approval:approve"}
    assert h.runner.run(cid)["status"] == "SUBMITTING"

    again = api.post(f"/cases/{cid}/approvals", json=body(h_), headers=doc)
    assert again.status_code == 409  # no longer awaiting approval


def test_only_reviewers_decide_and_denials_are_audited(harness: Harness) -> None:
    h = harness
    api = client(h)
    cid = h.new_case()
    h.runner.run(cid)
    bh = api.get(f"/cases/{cid}", headers=bearer(*AUDITOR)).json()["bundle"]["hash"]  # auditors can read
    for who in (ADMIN, AUDITOR, ("sam.norole",)):
        r = api.post(f"/cases/{cid}/approvals", json=body(bh), headers=bearer(*who))
        assert r.status_code == 403, who
    assert api.get(f"/cases/{cid}", headers=bearer("sam.norole")).status_code == 403
    with h.factory() as s:
        denied = s.execute(select(AuditEntry.actor, AuditEntry.policy_ids).where(
            AuditEntry.action == "policy.case.decide")).all()
    assert [a for a, _ in denied] == ["user:ada.admin", "user:audrey.audit", "user:sam.norole"]
    assert all(p == ["default-deny"] for _, p in denied)
    # A coordinator may decide; sending back needs a reason.
    r = api.post(f"/cases/{cid}/approvals", json=body(bh, "request_changes"), headers=bearer(*COORDINATOR))
    assert r.status_code == 422
    r = api.post(f"/cases/{cid}/approvals", json=body(bh, "request_changes", comments="Add the 6MWT."),
                 headers=bearer(*COORDINATOR))
    assert r.status_code == 201


def test_ai_answers_to_decisive_items_need_individual_acknowledgement(harness: Harness) -> None:
    h = harness
    h.cql.results = {k: v for k, v in CQL_RESULTS.items() if k not in ("TestContext", "TestRoomAir")}
    h.llm.responders["ExtractedFacts"] = lambda _u: {"facts": [REST_SPO2]}
    h.llm.responders["ProposedAnswers"] = lambda _u: {"answers": [
        answer("test.context", ["F1"], code="rest"), answer("test.room_air", ["F1"], boolean=True)]}
    api = client(h)
    cid = h.new_case()
    assert h.runner.run(cid)["status"] == "AWAITING_APPROVAL"
    doc = bearer(*CLINICIAN)
    case = api.get(f"/cases/{cid}", headers=doc).json()
    req = case["required_acks"]
    assert {"item:test.context", "item:test.room_air"} <= set(req)
    assert "decisive" in req["item:test.context"]
    ctx = next(a for a in case["answers"] if a["link_id"] == "test.context")
    assert ctx["method"] == "llm" and ctx["model"].startswith("fake/model-a")
    assert ctx["evidence"][0]["quote"] == "Resting SpO2 86% on room air"
    bh = case["bundle"]["hash"]

    partial = api.post(f"/cases/{cid}/approvals", json=body(bh, acknowledged=["item:test.context"]), headers=doc)
    assert partial.status_code == 422 and "item:test.room_air" in partial.json()["detail"]
    bogus = api.post(f"/cases/{cid}/approvals", json=body(bh, acknowledged=["item:dx"]), headers=doc)
    assert bogus.status_code == 422  # can't "acknowledge" something that isn't flagged
    ok = api.post(f"/cases/{cid}/approvals", json=body(bh, acknowledged=sorted(req)), headers=doc)
    assert ok.status_code == 201
    assert ok.json()["flags"] == ["fast_approval_with_flagged_items"]  # no console view before approving
    with h.factory() as s:
        acks = s.execute(select(AuditEntry.resource).where(AuditEntry.action == "review.acknowledged")).scalars().all()
    assert set(acks) == set(req)


def test_assist_only_flags_every_answer(harness: Harness) -> None:
    h = harness
    api = client(h)
    r = api.put("/admin/autonomy", json={"mode": "assist_only", "reason": "new model rollout"},
                headers=bearer(*CLINICIAN))
    assert r.status_code == 403
    r = api.put("/admin/autonomy", json={"mode": "assist_only", "reason": "new model rollout"},
                headers=bearer(*ADMIN))
    assert r.json() == {"mode": "assist_only", "previous": "normal"}
    cid = h.new_case()
    h.runner.run(cid)
    case = api.get(f"/cases/{cid}", headers=bearer(*CLINICIAN)).json()
    items = {k for k in case["required_acks"] if k.startswith("item:")}
    assert items == {f"item:{a['link_id']}" for a in case["answers"] if a["status"] == "verified"}


def test_critic_disagreeing_with_the_rules_is_flagged(harness: Harness) -> None:
    """The rules decide; the critic is advisory. When the critic calls a criterion met that the rules
    don't, the reviewer must acknowledge it (found reviewing the console: G1-REST at SpO2 89%)."""
    h = harness
    h.cql.results = {**CQL_RESULTS, "TestValue": 89.0}   # Group II level: G1-REST is not met
    h.ehr.upsert(note("Resting SpO2 89% on room air. 2+ dependent pitting edema bilateral lower extremities.\n"))
    h.llm.responders["ExtractedFacts"] = lambda _u: {"facts": [
        fact("dependent_edema", "2+ dependent pitting edema bilateral lower extremities", present=True)]}
    h.llm.responders["ProposedAnswers"] = lambda _u: {"answers": [answer("g2.edema", ["F1"], boolean=True)]}
    api = client(h)                                       # (the fake critic says "met" to everything)
    cid = h.new_case()
    assert h.runner.run(cid)["status"] == "AWAITING_APPROVAL"  # G2 qualifies
    case = api.get(f"/cases/{cid}", headers=bearer(*CLINICIAN)).json()
    by = {(f["criterion"], f["source"]): f for f in case["findings"]}
    disagreeing = [c for (c, src), f in by.items() if src == "llm" and f["disagrees"]]
    assert disagreeing == ["G1-REST"]
    for c in disagreeing:
        assert by[(c, "rules")]["status"] != "met"
        assert case["required_acks"][f"criterion:{c}"].startswith("policy critic says met; the rules say")
    agreeing = [c for (c, src), f in by.items() if src == "llm" and not f["disagrees"]]
    assert all(f"criterion:{c}" not in case["required_acks"] for c in agreeing)

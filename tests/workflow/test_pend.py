"""Pend tracking: the SLA clock starts at submission, the sweep raises at-risk at 75% and escalates at
100%, and a payer notification is a hint that triggers $inquire for the case it names."""
from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient
from sqlalchemy import select, text

from navigator.api.app import create_app
from navigator.commit.service import handle_submit
from navigator.db.models import AuditEntry, Case, CaseEvent
from navigator.sla import sweep
from navigator.tracker import handle_inquire
from tests.tokens import verifier
from tests.workflow.conftest import Harness


def pended_case(h: Harness) -> uuid.UUID:
    h.payer.pas_script = ["A4"]
    cid = h.new_case()
    h.runner.run(cid)
    h.approve(cid)
    h.runner.run(cid)
    [payload] = [p for p in h.outbox("commit.submit") if p["case_id"] == str(cid)]
    assert handle_submit(h.factory, h.payer, h.settings, payload) == "submitted: A4"  # type: ignore[arg-type]
    assert h.runner.run(cid)["status"] == "PENDED"
    with h.factory() as s, s.begin():  # free the harness's one order for the next case
        s.execute(text("UPDATE cases SET order_ref = :r WHERE id = :id"), {"r": f"DeviceRequest/done-{cid}", "id": cid})
    return cid


def case(h: Harness, cid: uuid.UUID) -> Case:
    with h.factory() as s:
        c = s.get(Case, cid)
        assert c is not None
        return c


def test_sla_clock_starts_at_submission_and_escalates_when_breached(harness: Harness) -> None:
    h = harness
    before = datetime.now(UTC)
    cid = pended_case(h)
    due = case(h, cid).decision_due_at
    assert due is not None and timedelta(days=7) <= due - before < timedelta(days=7, minutes=5)

    submitted = due - timedelta(days=7)
    assert sweep(h.factory, submitted + timedelta(days=3)) == {"at_risk": 0, "breached": 0}
    assert sweep(h.factory, submitted + timedelta(days=5, hours=6)) == {"at_risk": 1, "breached": 0}  # 75%
    assert case(h, cid).sla_state == "at_risk" and case(h, cid).status == "PENDED"
    assert sweep(h.factory, submitted + timedelta(days=6)) == {"at_risk": 0, "breached": 0}          # once only
    assert sweep(h.factory, due + timedelta(minutes=1)) == {"at_risk": 0, "breached": 1}
    c = case(h, cid)
    assert (c.sla_state, c.status) == ("breached", "ESCALATED")
    with h.factory() as s:
        events = [e for e, in s.execute(select(CaseEvent.event).where(CaseEvent.case_id == cid))]
        actions = set(s.execute(select(AuditEntry.action).where(AuditEntry.case_id == cid)).scalars())
    assert "sla_at_risk" in events and "escalated" in events
    assert {"sla.at_risk", "sla.breached"} <= actions


def test_expedited_requests_get_72_hours(harness: Harness) -> None:
    h = harness
    h.payer.pas_script = ["A4"]
    cid = h.new_case()
    with h.factory() as s, s.begin():
        s.get(Case, cid).priority = "expedited"  # type: ignore[union-attr]
    h.runner.run(cid)
    h.approve(cid)
    h.runner.run(cid)
    [payload] = h.outbox("commit.submit")
    handle_submit(h.factory, h.payer, h.settings, payload)  # type: ignore[arg-type]
    due = case(h, cid).decision_due_at
    assert due is not None and due - datetime.now(UTC) < timedelta(hours=72, minutes=1)


def test_payer_notification_triggers_inquire_for_the_named_case(harness: Harness) -> None:
    h = harness
    cid = pended_case(h)
    other = pended_case(h)
    api = TestClient(create_app(h.factory, h.settings, ehr=h.ehr, verifier=verifier()))  # type: ignore[arg-type]
    secret = {"X-Webhook-Secret": h.settings.payer_webhook_secret.get_secret_value()}
    h.payer.inquire_script = ["A1"]
    # what the payer would put in the notification: the ClaimResponse echoing our trace number
    claim_response = h.payer._response(h.payer._trace(_bundle(h, cid)), "A1")
    note = {"resourceType": "Bundle", "type": "history", "entry": [{"resource": claim_response}]}

    assert api.post("/webhooks/payer", json=note).status_code == 401
    r = api.post("/webhooks/payer", json=note, headers=secret)
    assert r.json() == {"status": "1 inquiry(ies) queued"}
    assert api.post("/webhooks/payer", json=note, headers=secret).json()["status"] == "1 inquiry(ies) queued"
    queued = [p for p in h.outbox("pas.inquire") if p["case_id"] == str(cid)]
    assert len(queued) == 2  # the scheduled poll + one for the notification (the repeat was deduped)
    assert not [p for p in h.outbox("pas.inquire") if p["case_id"] == str(other)][1:]
    assert handle_inquire(h.factory, h.payer, h.settings, queued[-1]) == "decided: A1"  # type: ignore[arg-type]

    heartbeat = api.post("/webhooks/payer", json={"resourceType": "Bundle", "type": "history"}, headers=secret)
    assert heartbeat.json()["status"] == "1 inquiry(ies) queued"  # can't tell which: every PENDED case


def _bundle(h: Harness, cid: uuid.UUID) -> dict:
    from navigator.workflow.transitions import latest_bundle
    with h.factory() as s:
        b = latest_bundle(s, cid)
        assert b is not None
        return b.bundle_json

"""Chaos scenarios that need no network faults (plan §8.5): an LLM outage parks the case; the
record changing after approval sends it back for review with nothing submitted."""
from __future__ import annotations

import pytest
from sqlalchemy import select

from navigator.db.models import AuditEntry, Case, CaseEvent, PasBundle
from navigator.errors import Unavailable
from tests.workflow.conftest import NOTE, Harness, note


def test_every_model_rate_limited_parks_the_case_and_it_resumes(harness: Harness) -> None:
    h = harness
    h.llm.down = True
    cid = h.new_case()
    with pytest.raises(Unavailable) as e:
        h.runner.run(cid)
    assert e.value.dependency == "llm"
    with h.factory() as s:
        case = s.get(Case, cid)
        parked = s.execute(select(CaseEvent).where(CaseEvent.case_id == cid,
                                                   CaseEvent.event == "parked")).scalars().all()
    assert case.status == "DOCS_IN_PROGRESS" and case.sub_status == "llm_quota"  # type: ignore[union-attr]
    assert len(parked) == 1
    with pytest.raises(Unavailable):
        h.runner.run(cid, "retry")                  # still down: no second "parked" event
    with h.factory() as s:
        assert len(s.execute(select(CaseEvent).where(CaseEvent.case_id == cid,
                                                     CaseEvent.event == "parked")).scalars().all()) == 1
    h.llm.down = False                              # quota back
    assert h.runner.run(cid, "retry")["status"] == "AWAITING_APPROVAL"
    with h.factory() as s:
        assert s.get(Case, cid).sub_status is None  # type: ignore[union-attr]


def _approve_then(h: Harness, change) -> object:  # type: ignore[no-untyped-def]
    cid = h.new_case()
    assert h.runner.run(cid)["status"] == "AWAITING_APPROVAL"
    h.approve(cid)
    change()
    return cid, h.runner.run(cid, "approval")["status"]


def test_new_observation_after_approval_sends_the_case_back(harness: Harness) -> None:
    h = harness
    cid, status = _approve_then(h, lambda: h.ehr.upsert({
        "resourceType": "Observation", "id": "spo2-2", "status": "final", "subject": {"reference": "Patient/p1"},
        "code": {"coding": [{"system": "http://loinc.org", "code": "59408-5"}]},
        "effectiveDateTime": "2026-11-30T10:00:00Z", "valueQuantity": {"value": 93.0, "unit": "%"}}))
    assert status == "AWAITING_APPROVAL"            # re-drafted, waiting for a NEW approval
    assert h.outbox("commit.submit") == [] and h.payer.submits == 0
    assert "DOCS_IN_PROGRESS" in h.path(cid)[-3:]
    with h.factory() as s:
        versions = s.execute(select(PasBundle.version).where(PasBundle.case_id == cid)).scalars().all()
        drift = s.execute(select(AuditEntry).where(AuditEntry.action == "evidence.drift")).scalar_one()
    assert sorted(versions) == [1, 2]               # the old approval was for v1; v2 needs its own
    assert "structured data changed" in drift.details["changes"][0]


def test_amended_note_after_approval_sends_the_case_back(harness: Harness) -> None:
    h = harness
    from tests.workflow.conftest import CQL_RESULTS, answer, fact
    h.cql.results = {k: v for k, v in CQL_RESULTS.items() if k != "TestContext"}
    h.llm.responders["ExtractedFacts"] = lambda _u: {"facts": [fact(
        "spo2_percent", "Resting SpO2 86% on room air", number=86, context="rest", oxygen="room_air")]}
    h.llm.responders["ProposedAnswers"] = lambda _u: {"answers": [answer("test.context", ["F1"], code="rest")]}
    cid, status = _approve_then(h, lambda: h.ehr.upsert(note(NOTE.replace("86%", "90%"))))
    assert h.payer.submits == 0 and h.outbox("commit.submit") == []
    with h.factory() as s:
        drift = s.execute(select(AuditEntry).where(AuditEntry.action == "evidence.drift")).scalar_one()
    assert any("text changed" in c for c in drift.details["changes"])


def test_unchanged_record_submits(harness: Harness) -> None:
    h = harness
    cid, status = _approve_then(h, lambda: None)
    assert status == "SUBMITTING"


def test_dropped_notification_the_poller_finds_the_decision(harness: Harness) -> None:
    """Scenario 3. The payer decides while the request is pended and never tells us (br-payer never
    does). Each poll is scheduled one interval after the last, and the first poll after the payer
    decides adopts the decision."""
    from datetime import UTC, datetime

    from navigator.commit.service import handle_submit
    from navigator.db.models import OutboxMessage
    from navigator.tracker import handle_inquire

    h = harness
    s = h.settings.model_copy(update={"inquiry_interval_seconds": 30.0})
    h.payer.pas_script, h.payer.inquire_script = ["A4"], ["A4", "A4", "A1"]
    cid = h.new_case()
    h.runner.run(cid)
    h.approve(cid)
    h.runner.run(cid)
    [payload] = h.outbox("commit.submit")
    assert handle_submit(h.factory, h.payer, s, payload) == "submitted: A4"  # type: ignore[arg-type]
    h.runner.deps.settings = s
    assert h.runner.run(cid)["status"] == "PENDED"
    results = []
    for _ in range(3):
        with h.factory() as db:
            msg = db.execute(select(OutboxMessage).where(OutboxMessage.topic == "pas.inquire",
                                                         OutboxMessage.done_at.is_(None))
                             .order_by(OutboxMessage.id.desc()).limit(1)).scalar_one()
            delay = (msg.available_at - msg.created_at).total_seconds()
        assert 29 <= delay <= 31, delay                  # each poll is scheduled one interval after the last
        results.append(handle_inquire(h.factory, h.payer, s, msg.payload))  # type: ignore[arg-type]
        with h.factory() as db, db.begin():
            db.execute(select(OutboxMessage).where(OutboxMessage.id == msg.id)).scalar_one().done_at = datetime.now(UTC)
    assert results == ["still pended", "still pended", "decided: A1"]
    assert h.runner.run(cid, "decided")["status"] == "CLOSED_APPROVED"

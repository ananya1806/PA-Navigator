"""The Letter Drafter: propose-only appeals for denials the record says were wrong."""
from __future__ import annotations

from sqlalchemy import select

from navigator.commit.service import handle_submit
from navigator.db.models import AppealDraftRow, AuditEntry, CaseEvent
from tests.workflow.conftest import CQL_RESULTS, Harness


def denied(h: Harness) -> object:
    h.payer.pas_script = ["A3"]
    cid = h.new_case()
    h.runner.run(cid)
    h.approve(cid)
    h.runner.run(cid)
    [payload] = h.outbox("commit.submit")
    handle_submit(h.factory, h.payer, h.settings, payload)  # type: ignore[arg-type]
    return cid, h.runner.run(cid, "submitted")["status"]


def events(h: Harness, cid: object, kind: str) -> list[CaseEvent]:
    with h.factory() as s:
        return list(s.execute(select(CaseEvent).where(CaseEvent.case_id == cid, CaseEvent.event == kind)).scalars())


def test_a_qualifying_request_the_payer_denied_gets_a_draft_never_sent(harness: Harness) -> None:
    h = harness
    cid, status = denied(h)
    assert status == "APPEAL_DRAFTED"
    with h.factory() as s:
        row = s.execute(select(AppealDraftRow).where(AppealDraftRow.case_id == cid)).scalar_one()
        audit = s.execute(select(AuditEntry).where(AuditEntry.action == "appeal.drafted")).scalar_one()
    args = [p for p in row.draft_json["paragraphs"] if p["kind"] == "argument"]
    assert args and all(c in row.items_json for p in args for c in p["cites"])
    assert audit.decision == "draft (not sent)" and audit.actor == "agent:appeal_drafter"
    assert h.payer.submits == 1                       # nothing more went to the payer
    sent = h.llm.called("AppealDraft")[0]
    assert "Lee" not in sent and "000123" not in sent  # pseudonymised like every other model call
    assert h.runner.run(cid, "again")["status"] == "APPEAL_DRAFTED"  # idempotent; the graph ends here


def test_no_appeal_against_the_record(harness: Harness) -> None:
    h = harness
    h.cql.results = {**CQL_RESULTS, "TestValue": 94.0}   # doesn't qualify: the payer's A3 is right
    cid, status = denied(h)
    assert status == "DENIED" and h.llm.called("AppealDraft") == []
    [ev] = events(h, cid, "no_appeal")
    assert "does not qualify" in (ev.reason or "")
    assert h.runner.run(cid, "again")["status"] == "DENIED"  # no loop back into the drafter


def test_a_drafter_that_invents_a_value_produces_no_draft(harness: Harness) -> None:
    h = harness

    def hijacked(_u: str) -> dict:
        return {"subject": "Reconsideration", "paragraphs": [
            {"kind": "opening", "text": "Please reconsider.", "cites": []},
            {"kind": "argument", "text": "Saturation was 79% [E1] per policy [P1].", "cites": ["E1", "P1"]}]}

    h.llm.responders["AppealDraft"] = hijacked
    cid, status = denied(h)
    assert status == "DENIED"
    with h.factory() as s:
        assert s.execute(select(AppealDraftRow).where(AppealDraftRow.case_id == cid)).first() is None
        failed = s.execute(select(AuditEntry).where(AuditEntry.action == "appeal.drafting_failed")).scalar_one()
    assert "79" in failed.details["error"]
    assert len(h.llm.called("AppealDraft")) == 2      # one repair attempt, then a person writes it


def test_the_console_shows_the_draft_with_real_details(harness: Harness) -> None:
    from fastapi.testclient import TestClient

    from navigator.api.app import create_app
    from tests.tokens import CLINICIAN, bearer, verifier

    h = harness
    cid, _ = denied(h)
    api = TestClient(create_app(h.factory, h.settings, ehr=h.ehr, verifier=verifier()))  # type: ignore[arg-type]
    page = api.get(f"/console/cases/{cid}", headers=bearer(*CLINICIAN))
    assert page.status_code == 200 and "Appeal draft" in page.text and "Nothing has been sent" in page.text
    assert "[PATIENT_NAME]" not in page.text
    assert api.get(f"/cases/{cid}", headers=bearer(*CLINICIAN)).json()["appeal"]["paragraphs"]

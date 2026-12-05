"""Autonomy modes, the kill switch and budgets, through the real workflow and the real Cedar policies."""
from __future__ import annotations

import copy
import uuid

import pytest
from sqlalchemy import select

from navigator.commit.service import handle_submit
from navigator.db.models import AuditEntry, LlmCall
from navigator.governance import autonomy_mode, set_autonomy_mode
from tests.workflow.conftest import Harness


def mode(h: Harness, m: str) -> None:
    with h.factory() as s, s.begin():
        set_autonomy_mode(s, m, "user:ada", "test")


def audit(h: Harness, action: str) -> list[AuditEntry]:
    with h.factory() as s:
        return list(s.execute(select(AuditEntry).where(AuditEntry.action == action)
                              .order_by(AuditEntry.seq)).scalars())


def last_reason(h: Harness, cid: uuid.UUID) -> str:
    from navigator.db.models import CaseEvent
    with h.factory() as s:
        return s.execute(select(CaseEvent.reason).where(CaseEvent.case_id == cid)
                         .order_by(CaseEvent.id.desc()).limit(1)).scalar_one() or ""


def test_kill_switch_stops_every_model_call_and_hands_the_case_to_a_person(harness: Harness) -> None:
    h = harness
    mode(h, "off")
    cid = h.new_case()
    assert h.runner.run(cid)["status"] == "ESCALATED"
    assert h.llm.calls == []                       # not one prompt left the building
    assert "DOCS_IN_PROGRESS" in h.path(cid)       # the deterministic steps (CRD, DTR, CQL) still ran
    assert "model call denied" in last_reason(h, cid)
    [denied] = audit(h, "policy.llm.complete")
    assert denied.policy_ids == ["forbid.autonomy-off"] and denied.decision == "denied"


def test_kill_switch_also_blocks_a_submission_already_approved(harness: Harness) -> None:
    h = harness
    cid = h.new_case()
    assert h.runner.run(cid)["status"] == "AWAITING_APPROVAL"
    h.approve(cid)
    assert h.runner.run(cid, "approval")["status"] == "SUBMITTING"
    mode(h, "off")
    [payload] = h.outbox("commit.submit")
    assert handle_submit(h.factory, h.payer, h.settings, payload).startswith("escalated: policy denied")  # type: ignore[arg-type]
    assert h.payer.submits == 0 and h.status(cid) == "ESCALATED"
    [event] = audit(h, "security.forbidden_action")
    assert event.decision == "pas.submit" and event.policy_ids == ["forbid.autonomy-off"]


def test_assist_only_never_auto_closes(harness: Harness) -> None:
    h = harness
    resp = copy.deepcopy(h.payer.crd_response)
    for e in resp["systemActions"][0]["resource"]["extension"][0]["extension"]:
        if e["url"] == "pa-needed":
            e["valueCode"] = "no-auth"
    h.payer.crd_response = resp
    mode(h, "assist_only")
    cid = h.new_case()
    assert h.runner.run(cid)["status"] == "ESCALATED"
    assert "CLOSED_NO_PA" not in h.path(cid) and "assist_only" in last_reason(h, cid)


def test_assist_only_still_drafts(harness: Harness) -> None:
    h = harness
    mode(h, "assist_only")
    cid = h.new_case()
    assert h.runner.run(cid)["status"] == "AWAITING_APPROVAL"  # acknowledgements are enforced at approval


def test_per_case_llm_budget(harness: Harness) -> None:
    h = harness
    cid = h.new_case()
    with h.factory() as s, s.begin():  # a case that already burned its budget (e.g. a looping critic)
        for i in range(25):
            s.add(LlmCall(case_id=cid, role="answer_mapper", model_alias="fake/model-a", model_id="model-a",
                          prompt_version="x", input_hash=f"h{i}", tokens_in=100, tokens_out=10, status="ok"))
    assert h.runner.run(cid)["status"] == "ESCALATED"
    assert h.llm.calls == []
    [denied] = audit(h, "policy.llm.complete")
    assert denied.policy_ids == ["forbid.llm-budget"] and denied.details["llm_calls"] == 25


def test_autonomy_changes_are_audited_and_validated(harness: Harness) -> None:
    h = harness
    with h.factory() as s, s.begin():
        assert autonomy_mode(s) == "normal"
        assert set_autonomy_mode(s, "assist_only", "user:ada", "payer outage") == "normal"
    with h.factory() as s:
        assert autonomy_mode(s) == "assist_only"
    [row] = audit(h, "autonomy.set")
    assert row.actor == "user:ada" and row.decision == "normal->assist_only"
    with h.factory() as s, s.begin(), pytest.raises(ValueError):
        set_autonomy_mode(s, "yolo", "user:ada", "")

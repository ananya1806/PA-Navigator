"""Conflicting-evidence suite: when sources disagree about the qualifying test, a person decides."""
from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from navigator.db.models import CaseEvent
from navigator.workflow.nodes import find_conflicts
from tests.workflow.conftest import Harness, fact, note


def ev(source: str, number: float, kind: str = "spo2_percent", ctx: str = "rest", oxygen: str = "room_air"):
    return SimpleNamespace(id=uuid.uuid4(), source_ref=source, quote=f"{number:g}",
                           value={"fact_type": kind, "number": number, "context": ctx, "oxygen": oxygen})


def obs(value: float, kind: str = "spo2_percent", ctx: str = "rest") -> dict:
    return {"kind": kind, "context": ctx, "value": value, "ref": "Observation/o1", "date": "2026-11-28"}


CASES = [
    ("note 86 vs chart 92", [ev("DocumentReference/n1", 86)], [obs(92)], True),
    ("note 87 vs chart 86: within ±1", [ev("DocumentReference/n1", 87)], [obs(86)], False),
    ("note 88 vs chart 90: just outside", [ev("DocumentReference/n1", 88)], [obs(90)], True),
    ("PaO2 50 vs 53: outside ±2", [ev("DocumentReference/n1", 50, "pao2_mmhg")], [obs(53, "pao2_mmhg")], True),
    ("PaO2 52 vs 54: within ±2", [ev("DocumentReference/n1", 52, "pao2_mmhg")], [obs(54, "pao2_mmhg")], False),
    ("different contexts are different tests", [ev("DocumentReference/n1", 85, ctx="exercise")], [obs(93)], False),
    ("a reading on oxygen isn't comparable", [ev("DocumentReference/n1", 95, oxygen="supplemental")], [obs(86)],
     False),
    ("oximetry vs ABG isn't comparable", [ev("DocumentReference/n1", 86)], [obs(60, "pao2_mmhg")], False),
    ("two notes disagree, nothing structured", [ev("DocumentReference/n1", 86), ev("DocumentReference/n2", 93)], [],
     True),
    ("repeat readings in one note", [ev("DocumentReference/n1", 86), ev("DocumentReference/n1", 89)], [], False),
    ("two notes agree", [ev("DocumentReference/n1", 86), ev("DocumentReference/n2", 87)], [], False),
    ("context not stated in the quote: still compared (golden 35, live pass^3)",
     [ev("DocumentReference/n1", 50, "pao2_mmhg", ctx="unknown", oxygen="unknown")], [obs(60, "pao2_mmhg")], True),
    ("context not stated, agrees with the chart", [ev("DocumentReference/n1", 86, ctx="unknown")], [obs(86)], False),
    ("context not stated, nothing of that kind charted", [ev("DocumentReference/n1", 86, ctx="unknown")],
     [obs(60, "pao2_mmhg")], False),
    ("context not stated, matches the charted rest value though exercise differs (golden 04)",
     [ev("DocumentReference/n1", 93, ctx="unknown")], [obs(93), obs(85, ctx="exercise")], False),
    ("context not stated, matches no charted context", [ev("DocumentReference/n1", 80, ctx="unknown")],
     [obs(93), obs(86, ctx="exercise")], True),
    ("context not stated, matches the charted exercise value (golden 04's 'fell to 85%')",
     [ev("DocumentReference/n1", 85, ctx="unknown")], [obs(93), obs(85, ctx="exercise")], False),
    ("context not stated vs a sleep reading only: expected to differ (golden 05)",
     [ev("DocumentReference/n1", 92, ctx="unknown")], [obs(86, ctx="sleep")], False),
    ("two notes vs a chart that settles it: compared to the chart",
     [ev("DocumentReference/n1", 86), ev("DocumentReference/n2", 93)], [obs(86)], True),
]


@pytest.mark.parametrize(("facts", "observations", "conflict"), [c[1:] for c in CASES], ids=[c[0] for c in CASES])
def test_conflict_detection(facts: list, observations: list, conflict: bool) -> None:
    assert bool(find_conflicts(facts, observations)) is conflict  # type: ignore[arg-type]


def test_two_notes_disagreeing_escalate_end_to_end(harness: Harness) -> None:
    h = harness
    h.cql.results = {"Diagnosis": "J44.9"}
    spo2 = h.ehr.read_ref("Observation/spo2-1")
    h.ehr.upsert({**spo2, "subject": {"reference": "Patient/someone-else"}})  # only the two notes
    h.ehr.upsert(note("Resting SpO2 86% on room air.\n", "n1", "2026-11-20"))
    h.ehr.upsert(note("Resting SpO2 93% on room air.\n", "n2", "2026-11-21"))

    def extractor(user: str) -> dict:
        n = 86 if "86%" in user else 93
        return {"facts": [fact("spo2_percent", f"Resting SpO2 {n}% on room air", number=n, context="rest",
                               oxygen="room_air")]}

    h.llm.responders["ExtractedFacts"] = extractor
    cid = h.new_case()
    assert h.runner.run(cid)["status"] == "ESCALATED"
    with h.factory() as s:
        reason = s.execute(select(CaseEvent.reason).where(CaseEvent.case_id == cid)
                           .order_by(CaseEvent.id.desc()).limit(1)).scalar_one()
    assert reason.startswith("conflicting evidence") and "DocumentReference/n2" in reason, reason

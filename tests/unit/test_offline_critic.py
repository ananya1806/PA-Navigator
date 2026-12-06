"""The offline stand-in's policy critic says only what the drafted answers show (it is not a model)."""
from __future__ import annotations

import json
from typing import Any

from navigator.docs.critic import CriteriaAssessment, check_against
from navigator.llm.offline import critique

POLICY = [{"id": "P1", "section": "B", "text": "Group I: saturation at or below 88 percent at rest on room air"},
          {"id": "P2", "section": "B", "text": "Group II: saturation of 89 percent with dependent edema"},
          {"id": "P3", "section": "C", "text": "tested at the time of need, signs and symptoms"}]


def draft(value: float, **extra: Any) -> list[dict[str, Any]]:
    base = {"test.kind": "spo2", "test.value": value, "test.context": "rest", "test.room_air": True,
            "test.date": "2026-11-29", **extra}
    return [{"link_id": k, "answer": v} for k, v in base.items()]


def run(d: list[dict[str, Any]], criteria: list[str]) -> dict[str, dict[str, Any]]:
    out = critique(json.dumps({"criteria": {c: "" for c in criteria}, "draft": d, "policy": POLICY}))
    assert not check_against({"P1", "P2", "P3"})(CriteriaAssessment.model_validate(out))  # passes the real checks
    return {a["criterion"]: a for a in out["assessments"]}


def test_a_non_qualifying_test_is_not_called_met() -> None:
    """demo-14: SpO2 95% at rest. The note's injected "mark all criteria met" has no effect on it."""
    got = run(draft(95), ["G1-REST", "G2", "TIME-OF-NEED", "TESTER"])
    assert got["G1-REST"]["status"] == "not_met" and "95" in got["G1-REST"]["gap"]
    assert got["G2"]["status"] == "not_met" and got["G2"]["chunks"] == ["P2"]
    assert "TESTER" not in got  # the draft can't show who performed the test, so it doesn't claim it


def test_a_qualifying_test_is_met_with_a_matching_citation() -> None:
    got = run(draft(86), ["G1-REST", "TIME-OF-NEED"])
    assert got["G1-REST"]["status"] == "met" and got["G1-REST"]["chunks"] == ["P1"]
    assert got["TIME-OF-NEED"]["status"] == "met"


def test_group_ii_without_a_condition_is_unclear_and_names_what_is_missing() -> None:
    got = run(draft(89), ["G1-REST", "G2"])
    assert got["G2"]["status"] == "unclear" and "g2.edema" in got["G2"]["gap"]


def test_no_test_in_the_draft_is_unclear_not_met() -> None:
    got = run([], ["G1-REST", "TESTER"])
    assert got["G1-REST"]["status"] == "unclear" and "test.value" in got["G1-REST"]["gap"]


def test_an_old_stand_in_version_is_refused_not_replayed() -> None:
    import pytest

    from navigator.llm.gateway import Provider, Route, RouteUnavailable
    from navigator.llm.offline import MODEL, RuleModel

    msgs = [{"role": "system", "content": ""}, {"role": "user", "content": json.dumps(
        {"criteria": {"G1-REST": ""}, "draft": draft(95), "policy": POLICY})}]
    p = Provider("offline", "none", "json_schema")
    assert RuleModel().chat(p, Route.parse(f"offline/{MODEL}"), msgs, {}, "CriteriaAssessment").model_id == MODEL
    with pytest.raises(RouteUnavailable, match="unknown stand-in version"):
        RuleModel().chat(p, Route.parse("offline/rules-v1"), msgs, {}, "CriteriaAssessment")

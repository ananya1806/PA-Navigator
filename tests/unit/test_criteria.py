"""NCD 240.2 criteria in Python. tests/integration/test_criteria_parity.py checks the same table
against the payer module's CQL, so the two can't drift."""
from __future__ import annotations

from datetime import date
from typing import Any

import pytest

from navigator.docs.criteria import evaluate

ORDER = date(2026, 12, 1)


def ans(**v: Any) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    for k, x in v.items():
        link = k.replace("__", ".")
        if isinstance(x, bool):
            out[link] = [{"valueBoolean": x}]
        elif isinstance(x, int | float):
            out[link] = [{"valueDecimal": float(x)}]
        elif link in ("test.kind", "test.context"):
            out[link] = [{"valueCoding": {"code": x}}]
        else:
            out[link] = [{"valueString" if link == "dx" else "valueDate": x}]
    return out


def base(**over: Any) -> dict[str, list[dict[str, Any]]]:
    v: dict[str, Any] = {"test__kind": "spo2", "test__value": 86, "test__context": "rest", "test__room_air": True,
                         "test__date": "2026-11-20"}
    v.update(over)
    return ans(**{k: x for k, x in v.items() if x is not None})


CASES = [
    ("g1 rest spo2", base(), "qualifies"),
    ("g1 rest abg", base(test__kind="pao2", test__value=54), "qualifies"),
    ("boundary 88", base(test__value=88), "qualifies"),
    ("g1 sleep", base(test__context="sleep", test__value=87), "qualifies"),
    ("exercise improved", base(test__context="exercise", test__value=85, ex__rest_value=93, ex__o2_improves=True),
     "qualifies"),
    ("exercise not improved", base(test__context="exercise", test__value=85, ex__rest_value=93,
                                   ex__o2_improves=False), "does_not_qualify"),
    ("exercise rest abnormal", base(test__context="exercise", test__value=85, ex__rest_value=87), "does_not_qualify"),
    ("exercise unknown improvement", base(test__context="exercise", test__value=85, ex__rest_value=93), "incomplete"),
    ("g2 edema", base(test__value=89, g2__edema=True), "qualifies"),
    ("g2 cor pulmonale", base(test__kind="pao2", test__value=58, g2__cor_pulmonale=True), "qualifies"),
    ("g2 hct", base(test__value=89, g2__hct=57), "qualifies"),
    ("g2 no condition", base(test__value=89, g2__edema=False, g2__cor_pulmonale=False, g2__hct=45),
     "does_not_qualify"),
    ("g2 unknown condition", base(test__value=89), "incomplete"),
    ("not qualifying", base(test__value=94), "does_not_qualify"),
    ("no test", ans(dx="J44.9"), "incomplete"),
    ("not room air", base(test__room_air=False), "incomplete"),
    ("context missing", base(test__context=None), "incomplete"),
]


@pytest.mark.parametrize(("name", "answers", "verdict"), CASES, ids=[c[0] for c in CASES])
def test_verdicts(name: str, answers: dict[str, Any], verdict: str) -> None:
    assert evaluate(answers, ORDER, 60).verdict == verdict


def test_missing_items_are_named() -> None:
    ev = evaluate(base(test__value=89), ORDER, 60)
    assert set(ev.missing) == {"g2.edema", "g2.cor_pulmonale", "g2.hct"}


def test_old_test_is_flagged_for_a_person_not_denied() -> None:
    ev = evaluate(base(test__date="2026-05-01"), ORDER, 60)
    assert ev.verdict == "qualifies" and ev.flags[0].startswith("time of need")

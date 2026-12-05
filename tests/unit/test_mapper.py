from __future__ import annotations

import json
import uuid
from datetime import date
from pathlib import Path

from navigator.docs.mapper import FactRef, MappedAnswer, answer_errors, to_fhir_answer

Q = json.loads((Path(__file__).resolve().parents[2] / "infra/payer/HomeOxygenMedicare/questionnaire.json").read_text())
ITEMS = {i["linkId"]: i for i in Q["item"]}
FACTS = {
    "F1": FactRef("F1", uuid.uuid4(), {"fact_type": "spo2_percent", "number": 86.0, "context": "rest",
                                       "oxygen": "room_air", "days_from_order": -11}),
    "F2": FactRef("F2", uuid.uuid4(), {"fact_type": "dependent_edema", "present": False}),
    "F3": FactRef("F3", uuid.uuid4(), {"fact_type": "cor_pulmonale", "present": True}),
    "F4": FactRef("F4", uuid.uuid4(), {"fact_type": "spo2_percent", "number": 91.0, "context": "exercise",
                                       "oxygen": "supplemental"}),
}


def errs(link: str, facts: list[str], **v: object) -> list[str]:
    return answer_errors(MappedAnswer(link_id=link, facts=facts, confidence=1, **v), ITEMS, FACTS)  # type: ignore[arg-type]


def test_answers_must_say_what_the_cited_facts_say() -> None:
    assert errs("test.value", ["F1"], number=86) == []
    assert errs("test.value", ["F1"], number=85)
    assert errs("test.kind", ["F1"], code="spo2") == []
    assert errs("test.kind", ["F1"], code="pao2")
    assert errs("test.context", ["F1"], code="rest") == []
    assert errs("test.context", ["F1"], code="exercise")
    assert errs("test.date", ["F1"], date_token="[DATE-11d]") == []
    assert errs("test.date", ["F1"], date_token="[DATE-3d]")


def test_room_air_comes_from_the_measurement() -> None:
    assert errs("test.room_air", ["F1"], boolean=True) == []
    assert errs("test.room_air", ["F1"], boolean=False)
    assert errs("test.room_air", ["F4"], boolean=True)  # measured on oxygen
    assert errs("test.room_air", ["F4"], boolean=False) == []


def test_findings_answer_only_their_own_item() -> None:
    assert errs("g2.edema", ["F2"], boolean=False) == []
    assert errs("g2.edema", ["F2"], boolean=True)       # contradicts "no edema"
    assert errs("g2.edema", ["F3"], boolean=True)       # cor pulmonale is not edema
    assert errs("g2.cor_pulmonale", ["F3"], boolean=True) == []
    assert errs("g2.cor_pulmonale", ["F1"], boolean=True)  # a number is not a finding


def test_shape_and_references_are_checked() -> None:
    assert errs("test.value", ["F9"], number=86)            # unknown fact
    assert errs("nope", ["F1"], number=86)                  # not an open item
    assert errs("test.value", ["F1"], number=86, boolean=True)  # two values
    assert errs("dx", ["F1"], number=86)                    # string items are not the mapper's


def test_fhir_answers_restore_real_dates_and_codings() -> None:
    a = MappedAnswer(link_id="test.date", facts=["F1"], confidence=1, date_token="[DATE-11d]")
    assert to_fhir_answer(a, ITEMS["test.date"], date(2026, 12, 1)) == [{"valueDate": "2026-11-20"}]
    c = MappedAnswer(link_id="test.context", facts=["F1"], confidence=1, code="rest")
    assert to_fhir_answer(c, ITEMS["test.context"], date(2026, 12, 1))[0]["valueCoding"]["code"] == "rest"

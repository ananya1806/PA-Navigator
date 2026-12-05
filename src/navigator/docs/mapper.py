"""Step 8: the Answer Mapper (§3.3).

Payer questionnaires differ from payer to payer, so mapping "facts we found" to "the items this payer
asks" is the LLM's job. It never sees a document: only the open items and facts that passed
extraction checks, each with a short id. Every answer must cite fact ids, and deterministic checks
reject an answer whose value isn't what the cited facts say. A rejected answer leaves the item
unanswered, which is allowed. An invented one is not.
"""
from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

ROLE = "answer_mapper"
PROMPT_VERSION = "mapper.v2"

SYSTEM = """You fill a payer's prior-authorization questionnaire for home oxygen from verified clinical facts.

Answer an item only when the listed facts directly support the answer. Leave out any item the facts
don't support: an unanswered item is acceptable, a guess is not.
- decimal items: set number. boolean items: set boolean. choice items: set code to one of the
  item's option codes. date items: set date_token to the cited fact's date token.
- facts: the ids of the facts your answer rests on (at least one).
- A measurement on supplemental oxygen is not a room-air result. A "room air" yes/no item is
  answered from the cited measurement's oxygen field. Use context-specific facts for exercise or
  sleep items.
- confidence: 1.0 when a fact states the answer outright, lower when it takes interpretation.
- hints, if present, are a reviewer's notes on what is still missing. Use them to look again, not as
  evidence."""


class MappedAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    link_id: str
    number: float | None = None
    boolean: bool | None = None
    code: str | None = None
    date_token: str | None = Field(default=None, pattern=r"^\[DATE[+-]\d+d\]$")
    facts: list[str] = Field(min_length=1, max_length=6)
    confidence: float = Field(ge=0, le=1)


class ProposedAnswers(BaseModel):
    model_config = ConfigDict(extra="forbid")
    answers: list[MappedAnswer] = Field(default_factory=list, max_length=40)


@dataclass(frozen=True)
class FactRef:
    short_id: str            # F1, F2, ... (what the model sees)
    evidence_id: uuid.UUID
    value: dict[str, Any]    # fact_type, number, present, context, oxygen, days_from_order


KIND_FOR_CODE = {"spo2": "spo2_percent", "pao2": "pao2_mmhg"}
# A yes/no finding may only answer an item that is about it: the item's text must name the topic.
TOPIC = {
    "dependent_edema": ("edema",),
    "congestive_heart_failure": ("heart failure",),
    "pulmonary_hypertension": ("pulmonary hypertension",),
    "cor_pulmonale": ("cor pulmonale", "pulmonary hypertension"),
    "o2_improves_exercise_hypoxemia": ("improv",),
    "test_by_treating_practitioner": ("treating",),
}


def item_view(item: dict[str, Any]) -> dict[str, Any]:
    out = {"link_id": item["linkId"], "type": item.get("type"), "text": item.get("text")}
    if item.get("answerOption"):
        out["options"] = {o["valueCoding"]["code"]: o["valueCoding"].get("display")
                          for o in item["answerOption"] if "valueCoding" in o}
    return out


def fact_view(f: FactRef) -> dict[str, Any]:
    v = {k: x for k, x in f.value.items() if x is not None and k != "days_from_order"}
    if f.value.get("days_from_order") is not None:
        v["date_token"] = f"[DATE{int(f.value['days_from_order']):+d}d]"
    return {"id": f.short_id, **v}


def user_message(items: list[dict[str, Any]], facts: list[FactRef], hints: list[str]) -> str:
    payload: dict[str, Any] = {"items": [item_view(i) for i in items], "facts": [fact_view(f) for f in facts]}
    if hints:
        payload["hints"] = hints
    return json.dumps(payload, indent=1, sort_keys=True)


def answer_errors(a: MappedAnswer, items: dict[str, dict[str, Any]], facts: dict[str, FactRef]) -> list[str]:
    item = items.get(a.link_id)
    if item is None:
        return [f"{a.link_id}: not an open item"]
    unknown = [f for f in a.facts if f not in facts]
    if unknown:
        return [f"{a.link_id}: unknown fact ids {unknown}"]
    cited = [facts[f].value for f in a.facts]
    t = item.get("type")
    set_fields = [k for k in ("number", "boolean", "code", "date_token") if getattr(a, k) is not None]
    want = {"decimal": "number", "integer": "number", "boolean": "boolean", "choice": "code",
            "open-choice": "code", "date": "date_token"}.get(str(t))
    if want is None:
        return [f"{a.link_id}: item type {t} is not answered by the mapper"]
    if set_fields != [want]:
        return [f"{a.link_id}: a {t} item needs exactly one value in '{want}', got {set_fields or 'none'}"]
    if want == "number":
        if not any(c.get("number") is not None and abs(float(c["number"]) - float(a.number or 0)) < 1e-6
                   for c in cited):
            return [f"{a.link_id}: {a.number} is not the number in any cited fact"]
    elif want == "boolean":
        text = str(item.get("text") or "").lower()
        if "room air" in text:  # answered by a measurement's oxygen qualifier, not by a finding
            quals = [c for c in cited if c.get("oxygen") in ("room_air", "supplemental")]
            if not quals:
                return [f"{a.link_id}: a room-air answer must cite a measurement whose oxygen is known"]
            if not any((c["oxygen"] == "room_air") == a.boolean for c in quals):
                return [f"{a.link_id}: {a.boolean} contradicts the cited measurement's oxygen"]
            return []
        findings = [c for c in cited if c.get("present") is not None]
        if not findings:
            return [f"{a.link_id}: a yes/no answer must cite a finding (a fact with 'present')"]
        off_topic = [c["fact_type"] for c in findings
                     if not any(w in text for w in TOPIC.get(str(c.get("fact_type")), ()))]
        if off_topic:
            return [f"{a.link_id}: the item does not ask about {', '.join(off_topic)}"]
        if not any(c["present"] == a.boolean for c in findings):
            return [f"{a.link_id}: {a.boolean} contradicts the cited findings"]
    elif want == "code":
        options = item_view(item).get("options", {})
        if a.code not in options:
            return [f"{a.link_id}: code {a.code!r} is not one of {sorted(options)}"]
        if a.code in KIND_FOR_CODE and not any(c.get("fact_type") == KIND_FOR_CODE[a.code] for c in cited):
            return [f"{a.link_id}: code {a.code} needs a cited {KIND_FOR_CODE[a.code]} fact"]
        if a.code in ("rest", "exercise", "sleep") and not any(c.get("context") == a.code for c in cited):
            return [f"{a.link_id}: no cited fact was measured at {a.code}"]
    elif want == "date_token":
        days = int(str(a.date_token)[5:-2])
        if not any(c.get("days_from_order") == days for c in cited):
            return [f"{a.link_id}: {a.date_token} is not the date of any cited fact"]
    return []


def check_against(items: dict[str, dict[str, Any]], facts: dict[str, FactRef]) -> Any:
    def check(out: ProposedAnswers) -> list[str]:
        errors: list[str] = []
        seen: set[str] = set()
        for a in out.answers:
            if a.link_id in seen:
                errors.append(f"{a.link_id}: answered twice")
            seen.add(a.link_id)
            errors += answer_errors(a, items, facts)
        return errors
    return check


def to_fhir_answer(a: MappedAnswer, item: dict[str, Any], order_date: date) -> list[dict[str, Any]]:
    if a.number is not None:
        return [{"valueInteger": int(a.number)}] if item.get("type") == "integer" else [{"valueDecimal": a.number}]
    if a.boolean is not None:
        return [{"valueBoolean": a.boolean}]
    if a.date_token is not None:
        return [{"valueDate": (order_date + timedelta(days=int(a.date_token[5:-2]))).isoformat()}]
    coding = next(o["valueCoding"] for o in item["answerOption"] if o.get("valueCoding", {}).get("code") == a.code)
    return [{"valueCoding": coding}]

"""Questionnaire helpers: walk items, read initialExpressions, coerce values into FHIR answers."""
from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

INITIAL_EXPRESSION = "http://hl7.org/fhir/uv/sdc/StructureDefinition/sdc-questionnaire-initialExpression"
GENDER_SYSTEM = "http://hl7.org/fhir/administrative-gender"


@dataclass(frozen=True)
class ItemExpression:
    language: str
    expression: str
    library: str | None  # canonical url|version for text/cql-identifier


def walk_items(items: list[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    for it in items:
        yield it
        yield from walk_items(it.get("item", []))


def answerable(q: dict[str, Any]) -> list[dict[str, Any]]:
    return [i for i in walk_items(q.get("item", [])) if i.get("type") not in ("group", "display")]


def initial_expression(item: dict[str, Any]) -> ItemExpression | None:
    for ext in item.get("extension", []):
        if ext.get("url") == INITIAL_EXPRESSION:
            ve = ext.get("valueExpression", {})
            return ItemExpression(ve.get("language", ""), ve.get("expression", ""), ve.get("reference"))
    return None


def to_answer(item: dict[str, Any], value: Any) -> list[dict[str, Any]] | None:
    """Coerce a CQL result into QuestionnaireResponse answers for this item type, or None if it can't
    be represented faithfully (then the item stays unanswered rather than getting a guessed value)."""
    if value is None or value == [] or value == "":
        return None
    t = item.get("type")
    if t in ("string", "text") and isinstance(value, str):
        return [{"valueString": value}]
    if t == "date" and isinstance(value, str) and len(value) >= 4:
        return [{"valueDate": value[:10]}]
    if t == "dateTime" and isinstance(value, str):
        return [{"valueDateTime": value}]
    if t == "boolean" and isinstance(value, bool):
        return [{"valueBoolean": value}]
    if t == "integer" and isinstance(value, int) and not isinstance(value, bool):
        return [{"valueInteger": value}]
    if t == "decimal" and isinstance(value, int | float) and not isinstance(value, bool):
        return [{"valueDecimal": value}]
    if t in ("choice", "open-choice") and isinstance(value, str):
        for opt in item.get("answerOption", []):
            c = opt.get("valueCoding") or {}
            if c.get("code") == value:
                return [{"valueCoding": c}]
        if "administrative-gender" in str(item.get("answerValueSet", "")):
            return [{"valueCoding": {"system": GENDER_SYSTEM, "code": value}}]
        return None
    return None


def build_response_items(q_items: list[dict[str, Any]],
                         answers: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """Mirror the questionnaire's nesting, keeping only answered items and non-empty groups."""
    out: list[dict[str, Any]] = []
    for it in q_items:
        if it.get("type") == "group":
            children = build_response_items(it.get("item", []), answers)
            if children:
                out.append({"linkId": it["linkId"], "text": it.get("text"), "item": children})
        elif it["linkId"] in answers:
            out.append({"linkId": it["linkId"], "text": it.get("text"), "answer": answers[it["linkId"]]})
    return [{k: v for k, v in i.items() if v is not None} for i in out]

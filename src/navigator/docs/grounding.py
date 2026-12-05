"""Step 9: grounding verification. Deterministic; runs after every proposed answer.

- fhir_element evidence: re-read the cited resource from the EHR, check it is the same content we
  cited (hash), and that the cited value is really there.
- cql_result evidence: produced by deterministic code from a hashed input; verified at creation.
- text_span evidence (facts from notes): re-read the document, check it is the same text (hash), that
  the quote sits at the cited offsets, and that the quote still states the cited value.
An answer whose evidence fails is BLOCKED and never reaches the bundle.
"""
from __future__ import annotations

from typing import Any

from navigator.errors import NotFoundError
from navigator.fhir.canonical import content_hash
from navigator.fhir.client import FhirClient


def _at_path(resource: dict[str, Any], path: str) -> Any:
    parts = path.split(".")
    if parts and parts[0] == resource.get("resourceType"):
        parts = parts[1:]
    cur: Any = resource
    for p in parts:
        if isinstance(cur, list):
            cur = cur[0] if cur else None
        cur = cur.get(p) if isinstance(cur, dict) else None
    return cur


def verify_evidence(ev: dict[str, Any], ehr: FhirClient) -> tuple[bool, str]:
    if ev["kind"] == "cql_result":
        return bool(ev.get("verified")), "deterministic CQL result"
    if ev["kind"] == "fhir_element":
        try:
            res = ehr.read_ref(ev["source_ref"])
        except NotFoundError:
            return False, f"{ev['source_ref']} no longer exists"
        if content_hash(res) != ev["source_hash"]:
            return False, f"{ev['source_ref']} changed since it was cited"
        actual = _at_path(res, ev.get("element_path") or "")
        if actual != ev.get("value"):
            return False, f"value at {ev.get('element_path')} is {actual!r}, cited {ev.get('value')!r}"
        return True, "re-read and matched"
    if ev["kind"] == "text_span":
        return _verify_text_span(ev, ehr)
    return False, f"unknown evidence kind {ev['kind']}"


def _verify_text_span(ev: dict[str, Any], ehr: FhirClient) -> tuple[bool, str]:
    from navigator.docs.extract import Fact, note_text, support_errors  # local: avoid an import cycle

    try:
        doc = ehr.read_ref(ev["source_ref"])
    except NotFoundError:
        return False, f"{ev['source_ref']} no longer exists"
    text = note_text(doc)
    if text is None:
        return False, f"{ev['source_ref']} has no text content"
    if content_hash({"text": text}) != ev["source_hash"]:
        return False, f"{ev['source_ref']} text changed since it was cited"
    start, end = ev.get("start_offset"), ev.get("end_offset")
    if start is None or end is None or text[start:end] != ev.get("quote"):
        return False, f"quote not found at {start}-{end} in {ev['source_ref']}"
    v = ev.get("value") or {}
    fact = Fact(fact_type=v["fact_type"], number=v.get("number"), present=v.get("present"), quote=ev["quote"])
    errs = support_errors(fact, ev["quote"])
    if errs:
        return False, "; ".join(errs)
    return True, "quote re-read at its offsets and states the value"

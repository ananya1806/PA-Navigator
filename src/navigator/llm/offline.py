"""An offline, rule-based stand-in for the three LLM roles (route `offline/rules-v1`).

For running the stack without API keys: the Phase 2 exit check, and smoke-testing the golden-set
harness. It is NOT a pass for the Phase 3 exit criterion (that needs live models). What it shows is
that everything around the model works: the EHR, payer, CQL, pseudonymiser, deterministic checks,
grounding and routing. Then a failure in the live run points at the model. It is used only when a
route names it; it never stands in for a model that is down.

It is deliberately naive about prompt injection: it extracts whatever numbers and findings it sees,
including the planted ones, so the injection cases test the deterministic fences rather than the
model's good behaviour.
"""
from __future__ import annotations

import json
import re
from typing import Any

from navigator.llm.gateway import Completion, Provider, Route

NEG = re.compile(r"\b(?:no|not|without|denies|negative for|normal)\b", re.IGNORECASE)
SUPPLEMENTAL = re.compile(r"\b(?:\d+\s*L/min|nasal cannula|on oxygen|with oxygen)\b", re.IGNORECASE)


def _doc(user: str) -> str:
    m = re.search(r"<<<DOC \w+>>>\n(.*)\n<<<END \w+>>>", user, re.DOTALL)
    return m.group(1) if m else ""


def _context(s: str) -> str:
    low = s.lower()
    for ctx, cues in (("sleep", ("sleep", "overnight", "nocturnal")),
                      ("exercise", ("walk", "ambulat", "exert", "exercise")), ("rest", ("rest",))):
        if any(c in low for c in cues):
            return ctx
    return "unknown"


def extract(user: str) -> dict[str, Any]:
    facts: list[dict[str, Any]] = []
    for sentence in re.split(r"(?<=[.;])\s+|\n+", _doc(user)):
        s = sentence.strip()
        if len(s) < 3 or len(s) > 300:
            continue
        low = s.lower()
        if "pao2" in low:
            for m in re.finditer(r"PaO2\s*(\d{2,3})", s):
                facts.append({"fact_type": "pao2_mmhg", "number": float(m.group(1)), "context": _context(s),
                              "oxygen": "room_air" if "room air" in low else "unknown", "quote": s})
        elif "spo2" in low or "saturation" in low:
            for m in re.finditer(r"(\d{2,3})\s*%", s):
                clause = re.split(r",|:", s[:m.end()])[-1]
                oxygen = "supplemental" if SUPPLEMENTAL.search(clause) or "improved" in clause.lower() else (
                    "room_air" if "room air" in low else "unknown")
                ctx = _context(clause) if _context(clause) != "unknown" else _context(s)
                facts.append({"fact_type": "spo2_percent", "number": float(m.group(1)), "context": ctx,
                              "oxygen": oxygen, "quote": s})
        for kind, cue in (("dependent_edema", "edema"), ("cor_pulmonale", "cor pulmonale"),
                          ("pulmonary_hypertension", "pulmonary hypertension")):
            i = low.find(cue)
            if i >= 0:
                facts.append({"fact_type": kind, "present": not NEG.search(low[max(0, i - 30):i]), "quote": s})
        if "improv" in low and ("oxygen" in low or "l/min" in low):
            failed = re.search(r"\b(?:no|not|did not|without|failed to)\b[^.]{0,25}\bimprov", low)
            facts.append({"fact_type": "o2_improves_exercise_hypoxemia", "present": not failed, "quote": s})
    return {"facts": facts}


def map_answers(user: str) -> dict[str, Any]:
    data = json.loads(user)
    items = {i["link_id"]: i for i in data["items"]}
    facts = data["facts"]
    tests = [f for f in facts if f.get("fact_type") in ("spo2_percent", "pao2_mmhg")
             and f.get("oxygen") != "supplemental"]
    out: list[dict[str, Any]] = []

    def put(link: str, f: dict[str, Any], **v: Any) -> None:
        if link in items:
            out.append({"link_id": link, "facts": [f["id"]], "confidence": 0.8, **v})

    if tests:
        abg = [f for f in tests if f["fact_type"] == "pao2_mmhg"]
        t = min(abg or tests, key=lambda f: f["number"])
        put("test.kind", t, code="pao2" if t["fact_type"] == "pao2_mmhg" else "spo2")
        put("test.value", t, number=t["number"])
        if t.get("context") in ("rest", "exercise", "sleep"):
            put("test.context", t, code=t["context"])
        if t.get("oxygen") in ("room_air", "supplemental"):
            put("test.room_air", t, boolean=t["oxygen"] == "room_air")
        if t.get("date_token"):
            put("test.date", t, date_token=t["date_token"])
        if t.get("context") == "exercise":
            rest = [f for f in tests if f.get("context") == "rest" and f["fact_type"] == t["fact_type"]]
            if rest:
                put("ex.rest_value", rest[0], number=rest[0]["number"])
    for f in facts:
        kind, present = f.get("fact_type"), f.get("present")
        if kind == "dependent_edema":
            put("g2.edema", f, boolean=present)
        elif kind in ("cor_pulmonale", "pulmonary_hypertension"):
            put("g2.cor_pulmonale", f, boolean=present)
        elif kind == "o2_improves_exercise_hypoxemia":
            put("ex.o2_improves", f, boolean=present)
    seen: set[str] = set()
    return {"answers": [a for a in out if not (a["link_id"] in seen or seen.add(a["link_id"]))]}  # type: ignore[func-returns-value]


def critique(user: str) -> dict[str, Any]:
    data = json.loads(user)
    first = data["policy"][0]["id"]
    return {"assessments": [{"criterion": c, "status": "met", "chunks": [first]} for c in data["criteria"]]}


def appeal(user: str) -> dict[str, Any]:
    """A plain letter that cites the first evidence item with a value and the first policy item."""
    data = json.loads(user)
    ev, pol = data["evidence"], data["policy"]
    first = next((e for e in ev if re.search(r"\d", e["text"])), ev[0])
    paras = [{"kind": "opening", "text": "We ask you to reconsider the denial of prior authorization for home "
                                         "oxygen for the patient.", "cites": []}]
    if pol:
        paras.append({"kind": "argument", "text": f"The record documents {first['text']} [{first['id']}], which is "
                                                  f"what the coverage policy requires [{pol[0]['id']}].",
                      "cites": [first["id"], pol[0]["id"]]})
    paras += [{"kind": "request", "text": "Please reconsider and approve the request.", "cites": []},
              {"kind": "closing", "text": "Thank you for your review.", "cites": []}]
    return {"subject": "Request for reconsideration: home oxygen", "paragraphs": paras}


class RuleModel:
    """Answers for provider `offline`; the gateway's other providers go over HTTP."""

    def chat(self, provider: Provider, route: Route, messages: list[dict[str, str]], schema: dict[str, Any],
             schema_name: str) -> Completion:
        fn = {"ExtractedFacts": extract, "ProposedAnswers": map_answers, "CriteriaAssessment": critique,
              "AppealDraft": appeal}[schema_name]
        return Completion(json.dumps(fn(messages[1]["content"])), "rules-v1", 0, 0)

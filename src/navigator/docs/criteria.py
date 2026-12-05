"""NCD 240.2 criteria over the drafted answers, deterministically (docs/glossary.md).

This decides the route; the LLM Policy Critic only explains and cites. Thresholds are arithmetic,
so a model never decides whether 89% is at or below 88%. The logic mirrors the payer module's CQL
(infra/payer/HomeOxygenMedicare/HomeOxygenMedicareRule.cql). A test in tests/unit/test_criteria.py
runs both on the same answers, so they can't drift silently.

Verdicts:
- qualifies: Group I (any pathway) or Group II is met on room air.
- does_not_qualify: the picture is complete and no group is met. The draft still goes to the
  clinician, honestly.
- incomplete: something decisive is missing. A person has to find it; the agent never fills it in.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any

CRITERIA = {
    "G1-REST": "Group I at rest: PaO2 <= 55 mm Hg or saturation <= 88% on room air",
    "G1-SLEEP": "Group I during sleep: PaO2 <= 55 or saturation <= 88% while asleep (awake values higher)",
    "G1-EXERCISE": "Group I with exercise: <= 55 / <= 88% during exercise, normal at rest, improved by oxygen",
    "G2": "Group II: PaO2 56-59 or saturation 89% plus dependent edema, pulmonary hypertension / cor "
          "pulmonale, or hematocrit > 56%",
    "TIME-OF-NEED": "The qualifying test was done at the time of need",
    "TESTER": "The test was ordered and evaluated by the treating practitioner, not a DME supplier",
}

# Questionnaire items whose value can decide the outcome. An AI-proposed answer to one of these needs
# a reviewer's individual acknowledgement before approval (plan §6.6).
DECISIVE_ITEMS = frozenset({"test.kind", "test.value", "test.context", "test.room_air", "test.date",
                            "ex.rest_value", "ex.o2_improves", "g2.edema", "g2.cor_pulmonale", "g2.hct"})


@dataclass(frozen=True)
class RuleResult:
    criterion: str
    status: str          # met | not_met | unknown
    why: str
    missing: tuple[str, ...] = ()


@dataclass
class Evaluation:
    verdict: str                                  # qualifies | does_not_qualify | incomplete
    results: list[RuleResult] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)


def value_of(answer: list[dict[str, Any]] | None) -> Any:
    if not answer:
        return None
    a = answer[0]
    for k in ("valueDecimal", "valueInteger", "valueBoolean", "valueDate", "valueString"):
        if k in a:
            return a[k]
    if "valueCoding" in a:
        return a["valueCoding"].get("code")
    return None


def evaluate(answers: dict[str, list[dict[str, Any]]], order_date: date, recency_days: int) -> Evaluation:
    v = {k: value_of(a) for k, a in answers.items()}
    kind, value, ctx, room_air = v.get("test.kind"), v.get("test.value"), v.get("test.context"), v.get("test.room_air")
    ev = Evaluation("incomplete")

    missing = [k for k, x in (("test.kind", kind), ("test.value", value), ("test.context", ctx),
                              ("test.room_air", room_air)) if x is None]
    if missing:
        ev.missing = missing
        ev.flags.append("no complete qualifying test" if value is None else "qualifying test incompletely documented")
        ev.results.append(RuleResult("G1-REST", "unknown", "qualifying test not documented", tuple(missing)))
        return ev
    if room_air is not True:
        ev.flags.append("qualifying test was not on room air")
        ev.results.append(RuleResult("G1-REST", "unknown", "test not on room air", ("test.room_air",)))
        ev.missing = ["test.room_air"]
        return ev

    n = float(value)  # type: ignore[arg-type]  # not None: checked with the other missing items above
    g1_level = n <= 55 if kind == "pao2" else n <= 88
    g2_level = 56 <= n <= 59 if kind == "pao2" else n == 89
    rest_normal_threshold = 56 if kind == "pao2" else 89

    # Group I, by pathway
    if ctx in ("rest", "sleep"):
        name = "G1-REST" if ctx == "rest" else "G1-SLEEP"
        ev.results.append(RuleResult(name, "met" if g1_level else "not_met",
                                     f"{kind} {n:g} at {ctx} on room air"))
    elif ctx == "exercise":
        rest, improves = v.get("ex.rest_value"), v.get("ex.o2_improves")
        if not g1_level:
            ev.results.append(RuleResult("G1-EXERCISE", "not_met", f"{kind} {n:g} during exercise"))
        elif rest is not None and float(rest) < rest_normal_threshold:
            ev.results.append(RuleResult("G1-EXERCISE", "not_met", f"resting value {float(rest):g} is not normal"))
        elif rest is not None and improves is False:
            ev.results.append(RuleResult("G1-EXERCISE", "not_met", "oxygen does not improve the exercise desaturation"))
        elif rest is not None and improves is True:
            ev.results.append(RuleResult("G1-EXERCISE", "met", f"{kind} {n:g} with exercise, {float(rest):g} at rest, "
                                         "improved on oxygen"))
        else:
            miss = tuple(k for k, x in (("ex.rest_value", rest), ("ex.o2_improves", improves)) if x is None)
            ev.results.append(RuleResult("G1-EXERCISE", "unknown", "exercise pathway needs the resting value and "
                                         "whether oxygen improves the desaturation", miss))

    # Group II
    if g2_level:
        edema, cor, hct = v.get("g2.edema"), v.get("g2.cor_pulmonale"), v.get("g2.hct")
        if edema is True or cor is True or (hct is not None and float(hct) > 56):
            ev.results.append(RuleResult("G2", "met", "Group II level with a qualifying condition"))
        elif edema is False and cor is False and hct is not None:
            ev.results.append(RuleResult("G2", "not_met", "Group II level but no qualifying condition"))
        else:
            miss = tuple(k for k, x in (("g2.edema", edema), ("g2.cor_pulmonale", cor), ("g2.hct", hct))
                         if x is None)
            ev.results.append(RuleResult("G2", "unknown", "Group II level; qualifying condition not established",
                                         miss))
    elif not g1_level:
        ev.results.append(RuleResult("G2", "not_met", f"{kind} {n:g} is above the Group II range"))

    # Time of need: NCD 240.2 has no fixed outpatient window, so an old test goes to a person.
    test_date = v.get("test.date")
    if test_date:
        age = (order_date - date.fromisoformat(str(test_date)[:10])).days
        if age > recency_days:
            ev.flags.append(f"time of need: qualifying test is {age} days old (review threshold {recency_days})")
            ev.results.append(RuleResult("TIME-OF-NEED", "unknown", f"test {age} days before the order"))
        else:
            ev.results.append(RuleResult("TIME-OF-NEED", "met", f"test {age} days before the order"))

    statuses = {r.criterion: r.status for r in ev.results}
    group_results = [s for c, s in statuses.items() if c.startswith(("G1", "G2"))]
    if "met" in group_results:
        ev.verdict = "qualifies"
    elif "unknown" in group_results:
        ev.verdict = "incomplete"
        ev.missing = sorted({m for r in ev.results for m in r.missing})
    else:
        ev.verdict = "does_not_qualify"
    return ev

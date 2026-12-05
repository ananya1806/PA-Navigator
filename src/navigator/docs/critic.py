"""Step 10: the Policy Critic (§3.3).

It reads the drafted answers (already grounded) and policy text from `policy_search` (trusted public
text), and assesses each criterion with citations. It is advisory: the route is decided by the
deterministic criteria in docs/criteria.py. The critic's value is the explanation and the citations
a reviewer sees, plus the hints that send the mapper back for a second look (max N rounds). Its
citations must resolve to retrieved chunks, or the output is rejected.
"""
from __future__ import annotations

import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from navigator.docs.criteria import CRITERIA
from navigator.policy.search import PolicyHit

ROLE = "policy_critic"
PROMPT_VERSION = "critic.v1"

Criterion = Literal["G1-REST", "G1-SLEEP", "G1-EXERCISE", "G2", "TIME-OF-NEED", "TESTER"]

SYSTEM = """You review a drafted prior-authorization questionnaire for home oxygen against the policy text given.

For each criterion that applies, decide from the drafted answers only:
- met: the answers establish it.
- not_met: the answers establish that it is not satisfied.
- unclear: something needed is missing or ambiguous. Say what in gap, in one sentence that names the
  questionnaire item if there is one.
Cite the policy chunk ids that state the requirement. Don't assume facts that aren't in the draft, and
don't restate the whole policy."""

QUERIES: dict[str, list[str]] = {
    "G1-REST": ["Group I", "arterial PO2 55", "saturation 88", "rest", "room air"],
    "G1-SLEEP": ["sleep", "awake", "decrease", "nocturnal"],
    "G1-EXERCISE": ["exercise", "room air", "improve", "oxygen"],
    "G2": ["Group II", "PO2 56 59", "saturation 89", "edema", "congestive heart failure", "pulmonary hypertension",
           "cor pulmonale", "erythrocythemia", "hematocrit"],
    "TIME-OF-NEED": ["time of need", "discharge", "signs symptoms"],
    "TESTER": ["treating practitioner", "DME supplier", "qualified provider", "laboratory"],
}


class Assessment(BaseModel):
    model_config = ConfigDict(extra="forbid")
    criterion: Criterion
    status: Literal["met", "not_met", "unclear"]
    chunks: list[str] = Field(min_length=1, max_length=4)
    gap: str | None = Field(default=None, max_length=300)


class CriteriaAssessment(BaseModel):
    model_config = ConfigDict(extra="forbid")
    assessments: list[Assessment] = Field(min_length=1, max_length=6)


def user_message(draft: list[dict[str, Any]], chunks: dict[str, PolicyHit], criteria: list[str]) -> str:
    return json.dumps({
        "criteria": {c: CRITERIA[c] for c in criteria},
        "draft": draft,
        "policy": [{"id": cid, "section": h.section, "text": h.text} for cid, h in chunks.items()],
    }, indent=1, sort_keys=True)


def check_against(chunk_ids: set[str]) -> Any:
    def check(out: CriteriaAssessment) -> list[str]:
        errors, seen = [], set()
        for a in out.assessments:
            if a.criterion in seen:
                errors.append(f"{a.criterion}: assessed twice")
            seen.add(a.criterion)
            bad = [c for c in a.chunks if c not in chunk_ids]
            if bad:
                errors.append(f"{a.criterion}: unknown policy chunk ids {bad}")
            if a.status != "met" and not a.gap:
                errors.append(f"{a.criterion}: {a.status} needs a gap")
        return errors
    return check

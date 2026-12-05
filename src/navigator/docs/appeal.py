"""The fourth LLM role: the Letter Drafter (plan §3.3), for requests the payer denied (A3).

Propose-only. The drafter writes a reconsideration letter for a person to review, edit and send
themselves; nothing here sends anything. It is only asked when our own deterministic criteria said
the request qualifies, so a letter never argues against the record (a denial of a request that
doesn't meet NCD 240.2 gets no draft, and the case says why).

What it sees: the denial, which criteria our rules found met, the evidence behind the answers that
were submitted (pseudonymised, each with an id E1, E2...), and the policy text those criteria rest on
(P1, P2...). What it must produce, checked deterministically before anyone sees it:
- every citation marker ([E1], [P2]) resolves to an item it was given, and each paragraph declares
  exactly the markers it uses;
- every argument cites at least one piece of evidence AND one piece of policy;
- every number in an argument appears in an item that argument cites (no invented values);
- no number at all outside arguments, no links, no email addresses.
One repair attempt; if the draft still fails, there is no draft and a person writes the appeal.
"""
from __future__ import annotations

import json
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

ROLE = "appeal_drafter"
PROMPT_VERSION = "appeal.v1"

SYSTEM = """You draft a short, factual letter asking a health plan to reconsider a denied prior authorization
for home oxygen. A clinician will review and edit it; you never send anything.

Use only the evidence and policy items given. Every argument paragraph states one point, cites the
evidence that shows it with its marker (for example [E1]) and the policy requirement it meets (for
example [P2]), and lists exactly those markers in cites. Copy numbers exactly as the cited items give
them; never add a number, date, value or fact that isn't in a cited item. Don't speculate about the
plan's reasons, don't threaten, and don't use the patient's identifiers: refer to "the patient" or use
the tokens exactly as given. Write plainly: an opening, one or more arguments, a request, a closing."""

MARKER = re.compile(r"\[([EP]\d{1,2})\]")
NUMBER = re.compile(r"(?<![\w.])\d+(?:\.\d+)?")
TOKEN = re.compile(r"\[[A-Z_]+(?:\d+)?\]|\[DATE[+-]\d+d\]")


class Paragraph(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["opening", "argument", "request", "closing"]
    text: str = Field(min_length=1, max_length=1200)
    cites: list[str] = Field(default_factory=list, max_length=8)


class AppealDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")
    subject: str = Field(min_length=1, max_length=200)
    paragraphs: list[Paragraph] = Field(min_length=2, max_length=8)


def user_message(denial: dict[str, Any], criteria: list[dict[str, Any]], evidence: dict[str, str],
                 policy: dict[str, dict[str, str]]) -> str:
    return json.dumps({"denial": denial, "criteria_met_by_our_review": criteria,
                       "evidence": [{"id": k, "text": v} for k, v in evidence.items()],
                       "policy": [{"id": k, **v} for k, v in policy.items()]}, indent=1, sort_keys=True)


def _numbers(text: str) -> set[str]:
    return {n.rstrip(".") for n in NUMBER.findall(TOKEN.sub(" ", text))}


def errors(draft: AppealDraft, evidence: dict[str, str], policy: dict[str, dict[str, str]]) -> list[str]:
    known = {**evidence, **{k: v["text"] for k, v in policy.items()}}
    out: list[str] = []
    if not any(p.kind == "argument" for p in draft.paragraphs):
        out.append("the letter needs at least one argument paragraph")
    for i, p in enumerate(draft.paragraphs):
        where = f"paragraph {i + 1} ({p.kind})"
        used = set(MARKER.findall(p.text))
        unknown = sorted((used | set(p.cites)) - set(known))
        if unknown:
            out.append(f"{where}: {', '.join(unknown)} is not an item you were given")
        if used != set(p.cites):
            out.append(f"{where}: markers in the text {sorted(used)} must equal cites {sorted(p.cites)}")
        if re.search(r"https?://|www\.|\S+@\S+\.\w+", p.text):
            out.append(f"{where}: no links or email addresses")
        nums = _numbers(MARKER.sub(" ", p.text))
        if p.kind == "argument":
            if not any(c.startswith("E") for c in p.cites) or not any(c.startswith("P") for c in p.cites):
                out.append(f"{where}: an argument must cite evidence (E..) and policy (P..)")
            cited = " ".join(known.get(c, "") for c in p.cites)
            invented = sorted(n for n in nums if n not in _numbers(cited))
            if invented:
                out.append(f"{where}: {', '.join(invented)} is not in the items this paragraph cites")
        elif nums:
            out.append(f"{where}: numbers belong in arguments, with a citation ({', '.join(sorted(nums))})")
    if _numbers(draft.subject):
        out.append("subject: no numbers")
    return out


def check_against(evidence: dict[str, str], policy: dict[str, dict[str, str]]) -> Any:
    def check(d: AppealDraft) -> list[str]:
        return errors(d, evidence, policy)
    return check


def render(draft: AppealDraft) -> str:
    """Plain text for a person to edit. Markers stay: they show where each claim comes from."""
    return f"Re: {draft.subject}\n\n" + "\n\n".join(p.text for p in draft.paragraphs)

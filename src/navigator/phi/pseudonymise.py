"""Pseudonymisation in front of every LLM call (§6.8).

Two sources of identifiers, applied together, longest match first:

1. **The patient's own identifiers, taken from the FHIR Patient resource**: names, identifiers (MRN,
   member id), phone numbers, emails, address parts and date of birth. These are replaced exactly,
   which a statistical NER model can't promise (it misses unusual names; Synthea's "Ann578" defeats
   most of them).
2. **Patterns** for identifiers we don't know in advance: emails, phone numbers, SSNs, MRN-like
   labels, a title followed by a name ("Dr. Rivera"), ages over 89, and dates.

Dates become relative day offsets from an anchor (the order date): "[DATE-5d]". Recency logic
still works and no calendar date leaves. Tokens are stable within one text, and `reveal()` maps
them back in deterministic code only. Offsets map both ways, so a quote the model gives in
pseudonymised text can be checked against the original document.

What this does not catch: a third party's name written without a title. NER can be layered on as
an extra source later; the leak check in the LLM gateway is the backstop for the patient's own
identifiers either way.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

MONTHS = ("january|february|march|april|may|june|july|august|september|october|november|december|"
          "jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec")
_MONTH_NUM = {m: i + 1 for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"])}

PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("EMAIL", re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")),
    ("SSN", re.compile(r"\b\d{3}-\d{2}-\d{4}\b")),
    ("PHONE", re.compile(r"(?<!\d)(?:\+?1[ .-]?)?\(?\d{3}\)?[ .-]?\d{3}[ .-]\d{4}(?!\d)")),
    ("ID", re.compile(r"\b(?:MRN|MBI|member id|acct|account)\s*[:#]?\s*[A-Z0-9-]{4,}\b", re.IGNORECASE)),
    ("PERSON", re.compile(r"\b(?:Dr|Mr|Mrs|Ms|Miss|Mx|Prof)\.?\s+[A-Z][A-Za-z'-]+(?:\s+[A-Z][A-Za-z'-]+)?")),
    ("AGE", re.compile(r"\b(?:9\d|1[0-1]\d)\s*(?:-|\s)?(?:years?[- ]old|y/?o|yrs?)\b", re.IGNORECASE)),
]
DATE_PATTERNS = [
    re.compile(r"\b(\d{4})-(\d{2})-(\d{2})(?:T[\d:.]+(?:Z|[+-]\d{2}:?\d{2})?)?\b"),
    re.compile(r"\b(\d{1,2})/(\d{1,2})/(\d{4}|\d{2})\b"),
    re.compile(rf"\b({MONTHS})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s+(\d{{4}})\b", re.IGNORECASE),
    re.compile(rf"\b(\d{{1,2}})\s+({MONTHS})\.?,?\s+(\d{{4}})\b", re.IGNORECASE),
]
TOKEN = re.compile(r"\[(?:[A-Z]+(?:_[A-Z]+)*(?:_\d+)?|DATE[+-]\d+d|AGE>89)\]")


@dataclass(frozen=True)
class Replacement:
    start: int        # in the original text
    end: int
    token: str
    original: str


@dataclass
class Pseudonymised:
    original: str
    text: str
    replacements: list[Replacement] = field(default_factory=list)  # sorted by start
    _pseudo_starts: list[int] = field(default_factory=list)

    def to_original_span(self, start: int, end: int) -> tuple[int, int]:
        """Map a [start, end) span of the pseudonymised text to the original text. A span that cuts
        into a token is widened to the whole replaced value."""
        return self._map(start, False), self._map(end, True)

    def _map(self, pos: int, is_end: bool) -> int:
        shift = 0
        for r, ps in zip(self.replacements, self._pseudo_starts, strict=True):
            if pos <= ps:
                break
            if pos < ps + len(r.token):  # inside a token: widen to the whole original value
                return r.end if is_end else r.start
            shift += (r.end - r.start) - len(r.token)
        return pos + shift

    def reveal(self, s: str) -> str:
        """Tokens back to the original values. Deterministic code only; never sent to a model."""
        table: dict[str, str] = {}
        for r in self.replacements:
            table.setdefault(r.token, r.original)
        return TOKEN.sub(lambda m: table.get(m.group(0), m.group(0)), s)


class Pseudonymiser:
    def __init__(self, patient: dict[str, Any], anchor: date) -> None:
        self.anchor = anchor
        self.known: list[tuple[str, str]] = []  # (value, token), longest first
        names = patient.get("name") or []
        for n in names:
            given = [g for g in n.get("given", []) if len(g) >= 2]
            family = n.get("family") if len(n.get("family") or "") >= 2 else None
            if given and family:
                self.known.append((" ".join([*given, family]), "[PATIENT_NAME]"))
                self.known.append((f"{given[0]} {family}", "[PATIENT_NAME]"))
                self.known.append((f"{family}, {given[0]}", "[PATIENT_NAME]"))
            for g in given:
                self.known.append((g, "[PATIENT_GIVEN]"))
            if family:
                self.known.append((family, "[PATIENT_FAMILY]"))
        for i, ident in enumerate(patient.get("identifier", []) or []):
            v = str(ident.get("value") or "")
            if len(v) >= 4:
                self.known.append((v, f"[ID_{i + 1}]"))
        for i, t in enumerate(patient.get("telecom", []) or []):
            v = str(t.get("value") or "")
            if len(v) >= 4:
                self.known.append((v, "[EMAIL]" if t.get("system") == "email" else f"[PHONE_{i + 1}]"))
        parts = [p for a in patient.get("address", []) or []
                 for p in [*(a.get("line") or []), a.get("city"), a.get("postalCode")] if p and len(str(p)) >= 3]
        for i, part in enumerate(dict.fromkeys(str(p) for p in parts)):
            self.known.append((part, f"[ADDRESS_{i + 1}]"))
        self.birth = _parse_date(patient["birthDate"]) if patient.get("birthDate") else None
        if self.birth:
            b = self.birth
            for form in (b.isoformat(), f"{b.month:02d}/{b.day:02d}/{b.year}", f"{b.month}/{b.day}/{b.year}",
                         b.strftime("%B %-d, %Y"), b.strftime("%b %-d, %Y")):
                self.known.append((form, "[DOB]"))
        self._display = list(self.known)  # as written above: "Given Family" is the first name form
        self.known.sort(key=lambda kv: -len(kv[0]))

    def reveal(self, text: str) -> str:
        """Tokens in model output back to this patient's real values, for a person to read (the appeal
        letter). Deterministic code only; the result is never sent to a model."""
        table: dict[str, str] = {}
        for value, token in self._display:  # first form written: "Ann Beth Lee", not "Lee, Ann"
            table.setdefault(token, value)
        if self.birth:
            table["[DOB]"] = self.birth.isoformat()

        def one(m: re.Match[str]) -> str:
            tok = m.group(0)
            d = re.fullmatch(r"\[DATE([+-]\d+)d\]", tok)
            if d:
                return (self.anchor + timedelta(days=int(d.group(1)))).isoformat()
            return table.get(tok, tok)

        return TOKEN.sub(one, text)

    def identifiers(self) -> list[str]:
        """Values that must never appear in anything sent to a model (the gateway's leak check)."""
        out = {v for v, _ in self.known if len(v) >= 3}
        return sorted(out, key=lambda v: -len(v))

    def apply(self, text: str) -> Pseudonymised:
        found: list[Replacement] = []

        def take(start: int, end: int, token: str) -> None:
            if any(start < r.end and r.start < end for r in found):
                return  # overlaps something already replaced (longer / earlier wins)
            found.append(Replacement(start, end, token, text[start:end]))

        counters: dict[str, dict[str, int]] = {}

        def numbered(kind: str, m: re.Match[str]) -> None:
            seen = counters.setdefault(kind, {})
            n = seen.setdefault(m.group(0).lower(), len(seen) + 1)
            take(m.start(), m.end(), f"[{kind}_{n}]")

        # Whole emails first: a name inside one (grace.o@...) must not split it and leave the domain.
        for m in PATTERNS[0][1].finditer(text):
            numbered("EMAIL", m)
        for value, token in self.known:
            for m in re.finditer(rf"(?<!\w){re.escape(value)}(?!\w)", text, re.IGNORECASE):
                take(m.start(), m.end(), token)
        for pat in DATE_PATTERNS:
            for m in pat.finditer(text):
                d = _match_date(m)
                if d is None:
                    continue
                if self.birth and d == self.birth:
                    take(m.start(), m.end(), "[DOB]")
                else:
                    take(m.start(), m.end(), f"[DATE{(d - self.anchor).days:+d}d]")
        for kind, pat in PATTERNS[1:]:
            for m in pat.finditer(text):
                if kind == "AGE":
                    take(m.start(), m.end(), "[AGE>89]")
                else:
                    numbered(kind, m)

        found.sort(key=lambda r: r.start)
        parts, pos, starts, out_len = [], 0, [], 0
        for r in found:
            parts.append(text[pos:r.start])
            out_len += r.start - pos
            starts.append(out_len)
            parts.append(r.token)
            out_len += len(r.token)
            pos = r.end
        parts.append(text[pos:])
        return Pseudonymised(text, "".join(parts), found, starts)


def _parse_date(s: str) -> date | None:
    try:
        return datetime.fromisoformat(s[:10]).date()
    except ValueError:
        return None


def _match_date(m: re.Match[str]) -> date | None:
    g = m.groups()
    try:
        if g[0].isdigit() and len(g[0]) == 4:                      # ISO
            return date(int(g[0]), int(g[1]), int(g[2]))
        if g[0].isdigit() and g[1].isdigit():                      # m/d/y
            y = int(g[2]) + (2000 if len(g[2]) == 2 else 0)
            return date(y, int(g[0]), int(g[1]))
        if not g[0].isdigit():                                     # Month d, y
            return date(int(g[2]), _MONTH_NUM[g[0].lower()[:3]], int(g[1]))
        return date(int(g[2]), _MONTH_NUM[g[1].lower()[:3]], int(g[0]))  # d Month y
    except (ValueError, KeyError):
        return None


def contains_identifier(text: str, identifiers: list[str]) -> str | None:
    """The first patient identifier found in `text` (word-bounded, case-insensitive), else None."""
    for v in identifiers:
        if re.search(rf"(?<!\w){re.escape(v)}(?!\w)", text, re.IGNORECASE):
            return v
    return None

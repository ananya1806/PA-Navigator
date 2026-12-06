"""PAS: submit a prior-authorization request and ask about its status.

Decision codes are X12 review actions, per item, at
ClaimResponse.item.adjudication.extension[reviewAction].extension[reviewActionCode]:
A1 certified in total, A2 certified partial, A3 not certified, A4 pended, NA no action required.

Payers deviate. The reference payer sends **A2 "Not Certified"** for a denial and **A3 "Not
Required"** when no rule applies (verified in Phase 3 against br-payer's PasCoverageEvaluator).
Reading those codes at face value would turn a denial into a partial approval. So each payer has a
review-action profile that maps (code, display) to the X12 meaning, and everything downstream speaks
standard X12 only. A code whose display contradicts the profile is unrecognised, and the case
escalates rather than guessing.

The reference payer's $inquire is query-by-example on patient / provider / service, so it can hand
back a *different* claim's response. We only adopt a ClaimResponse whose echoed item trace number is
our idempotency key (verified in Phase 2 against br-payer).
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from navigator.errors import PermanentError
from navigator.payer.http import PayerHttp

PAS = "http://hl7.org/fhir/us/davinci-pas/StructureDefinition/"
REVIEW_ACTION = PAS + "extension-reviewAction"
REVIEW_ACTION_CODE = PAS + "extension-reviewActionCode"
ITEM_TRACE = PAS + "extension-itemTraceNumber"
ADMIN_REF = PAS + "extension-administrationReferenceNumber"
# Worst item wins: one denied line makes the request denied. Codes here are standard X12 306.
SEVERITY = {"A3": 6, "A6": 5, "A2": 4, "CT": 3, "A4": 2, "A1": 1, "NA": 0}

# payer profile -> raw code -> (expected display, lower-case, X12 meaning)
REVIEW_ACTION_PROFILES: dict[str, dict[str, tuple[str, str]]] = {
    "x12": {},
    "davinci-br-payer": {"A2": ("not certified", "A3"), "A3": ("not required", "NA")},
}


def normalize_review_action(code: str, display: str | None, profile: str) -> str | None:
    """The X12 meaning of a payer's review action code, or None if it can't be trusted."""
    overrides = REVIEW_ACTION_PROFILES[profile]
    if code in overrides:
        expected, meaning = overrides[code]
        return meaning if (display or "").strip().lower() == expected else None
    return code if code in SEVERITY else None


@dataclass(frozen=True)
class PasDecision:
    claim_response_id: str | None
    review_action: str | None          # standard X12 meaning, after the payer profile
    auth_number: str | None
    item_traces: list[str]
    matched: bool
    communication_requests: list[dict[str, Any]] = field(default_factory=list)
    raw_actions: list[str] = field(default_factory=list)  # what the payer literally sent, for the audit
    errors: list[str] = field(default_factory=list)  # ClaimResponse.error: the payer couldn't process it


def _claim_responses(bundle: dict[str, Any]) -> list[dict[str, Any]]:
    return [e["resource"] for e in bundle.get("entry", [])
            if e.get("resource", {}).get("resourceType") == "ClaimResponse"]


def _codes(cc: dict[str, Any]) -> str:
    codings = [f"{c.get('code')} {c.get('display') or ''}".strip() for c in cc.get("coding", []) if c.get("code")]
    return ", ".join(codings) or cc.get("text") or "unspecified"


def claim_response_errors(cr: dict[str, Any]) -> list[str]:
    """ClaimResponse.error entries (PAS: the request could not be processed), as readable lines."""
    out = []
    for e in cr.get("error", []) or []:
        where = " ".join(f"{k}={e[k]}" for k in ("itemSequence", "detailSequence", "subDetailSequence") if k in e)
        out.append(f"{_codes(e.get('code', {}))}{f' ({where})' if where else ''}")
    return out


def outcome_summary(error_text: str) -> str | None:
    """The issues of an OperationOutcome found in an HTTP error message, as one readable line."""
    start = error_text.find("{")
    if start < 0:
        return None
    try:
        oo = json.loads(error_text[start:])
    except ValueError:
        return None
    if not isinstance(oo, dict) or oo.get("resourceType") != "OperationOutcome":
        return None
    issues = [f"{i.get('severity', '?')} {i.get('code', '?')}: "
              f"{i.get('diagnostics') or i.get('details', {}).get('text') or _codes(i.get('details', {}))}"
              for i in oo.get("issue", [])]
    return "; ".join(issues) or None


def unwrap_inquiry(response: dict[str, Any]) -> dict[str, Any]:
    """$inquire returns Parameters{responseBundle}; $submit returns the Bundle directly."""
    if response.get("resourceType") == "Parameters":
        for p in response.get("parameter", []):
            if p.get("name") == "responseBundle" and isinstance(p.get("resource"), dict):
                return p["resource"]  # type: ignore[no-any-return]
        return {"resourceType": "Bundle", "entry": []}
    return response


def parse_claim_response(bundle: dict[str, Any], expected_trace: str, profile: str = "x12") -> PasDecision:
    crs = _claim_responses(bundle)
    comms = [e["resource"] for e in bundle.get("entry", [])
             if e.get("resource", {}).get("resourceType") == "CommunicationRequest"]
    for cr in crs:
        traces: list[str] = []
        actions: list[str | None] = []
        raw: list[str] = []
        review_number: str | None = None
        auth = cr.get("preAuthRef")
        for item in cr.get("item", []):
            for ext in item.get("extension", []):
                if ext.get("url") == ITEM_TRACE:
                    traces.append(str(ext.get("valueIdentifier", {}).get("value")))
                elif ext.get("url") == ADMIN_REF and not auth:
                    auth = ext.get("valueString")
            for adj in item.get("adjudication", []):
                for ra in adj.get("extension", []):
                    if ra.get("url") != REVIEW_ACTION:
                        continue
                    for sub in ra.get("extension", []):
                        if sub.get("url") == REVIEW_ACTION_CODE:
                            for c in sub.get("valueCodeableConcept", {}).get("coding", []):
                                if c.get("code"):
                                    raw.append(f"{c['code']} {c.get('display') or ''}".strip())
                                    actions.append(normalize_review_action(c["code"], c.get("display"), profile))
                        elif sub.get("url") == "number" and sub.get("valueString"):
                            review_number = sub["valueString"]  # the payer's authorization number
        # Ours if our key comes back, as the item trace (br-payer) or as the ClaimResponse identifier
        # (Inferno's simulated payer). The key is a UUID unique to one bundle version, so either is
        # unambiguous; anything else (e.g. $inquire's query-by-example returning another claim) is not ours.
        echoed = {str(i.get("value")) for i in cr.get("identifier", []) or [] if i.get("value")}
        if expected_trace in traces or expected_trace in echoed:
            # Any untrusted code makes the whole decision unrecognised (fail closed).
            known = [a for a in actions if a is not None]
            action = max(known, key=SEVERITY.__getitem__) if known and len(known) == len(actions) else None
            # preAuthRef, else reviewAction.number (br-payer's A1), else the administration reference
            return PasDecision(cr.get("id"), action, cr.get("preAuthRef") or review_number or auth, traces, True,
                               comms, raw, claim_response_errors(cr))
    seen = sorted({t for cr in crs for i in cr.get("item", []) for e in i.get("extension", [])
                   if e.get("url") == ITEM_TRACE for t in [str(e.get("valueIdentifier", {}).get("value"))]})
    return PasDecision(None, None, None, seen, False, comms)


class PasClient:
    def __init__(self, http: PayerHttp, submit_timeout: float = 30.0) -> None:
        self.http = http
        self.submit_timeout = submit_timeout

    def ready(self) -> None:
        """Raise Unavailable now if the payer's circuit is open: before the caller records an attempt."""
        self.http.breaker.check("$submit")

    def submit(self, bundle: dict[str, Any]) -> dict[str, Any]:
        # retry=False: a lost response must be reconciled with $inquire, never blindly resent.
        resp = self.http.post_json("/fhir/Claim/$submit", bundle, retry=False, timeout=self.submit_timeout)
        if resp.get("resourceType") != "Bundle":
            raise PermanentError(f"$submit returned {resp.get('resourceType')}, expected Bundle")
        return resp

    def inquire(self, bundle: dict[str, Any]) -> dict[str, Any]:
        return unwrap_inquiry(self.http.post_json("/fhir/Claim/$inquire", bundle))

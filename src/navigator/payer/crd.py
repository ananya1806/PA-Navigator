"""CRD: ask the payer, at order-sign time, whether this order needs prior authorization.

The answer comes back as a `coverage-information` extension (CRD 2.x), usually inside a systemAction
that updates the order. The parser is deliberately strict: if there is no coverage-information, or
the pieces disagree, the result is UNKNOWN and the case escalates. We never conclude "no PA needed"
from an absence of evidence.
"""
from __future__ import annotations

import uuid
from dataclasses import asdict, dataclass, field
from typing import Any, Literal

from navigator.payer.http import PayerHttp

COVERAGE_INFO_URL = "http://hl7.org/fhir/us/davinci-crd/StructureDefinition/ext-coverage-information"
SERVICE_PATH = "/cds-services/order-sign-crd"

Requirement = Literal["pa_needed", "no_pa", "unknown"]


@dataclass(frozen=True)
class CoverageInfo:
    coverage: str | None
    covered: str | None
    pa_needed: str | None
    doc_needed: list[str]
    questionnaires: list[str]
    assertion_id: str | None
    reason: str | None


@dataclass(frozen=True)
class CrdDecision:
    requirement: Requirement
    questionnaires: list[str] = field(default_factory=list)
    assertion_ids: list[str] = field(default_factory=list)
    why: str = ""
    infos: list[CoverageInfo] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        return asdict(self)


def build_order_sign_request(*, order: dict[str, Any], patient: dict[str, Any], coverage: dict[str, Any],
                             payer_org: dict[str, Any] | None, user_ref: str, fhir_server: str,
                             hook_instance: str | None = None) -> dict[str, Any]:
    """A CDS Hooks order-sign request with everything the payer needs in prefetch, so it never has to
    call back into the EHR (we give the payer no token for that)."""
    cov_entries = [{"resource": coverage}] + ([{"resource": payer_org}] if payer_org else [])
    return {
        "hookInstance": hook_instance or str(uuid.uuid4()),
        "hook": "order-sign",
        "fhirServer": fhir_server,
        "context": {
            "userId": user_ref,
            "patientId": patient["id"],
            "draftOrders": {"resourceType": "Bundle", "type": "collection", "entry": [{"resource": order}]},
        },
        "prefetch": {
            "patient": patient,
            "coverage": {"resourceType": "Bundle", "type": "collection", "entry": cov_entries},
        },
    }


def _coverage_infos(obj: Any, out: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if isinstance(obj, dict):
        if obj.get("url") == COVERAGE_INFO_URL:
            out.append(obj)
        for v in obj.values():
            _coverage_infos(v, out)
    elif isinstance(obj, list):
        for v in obj:
            _coverage_infos(v, out)
    return out


def _parse_info(ext: dict[str, Any]) -> CoverageInfo:
    def vals(name: str) -> list[Any]:
        found = []
        for e in ext.get("extension", []):
            if e.get("url") == name:
                found.append(next((v for k, v in e.items() if k.startswith("value")), None))
        return found

    def one(name: str) -> Any:
        v = vals(name)
        return v[0] if v else None

    cov = one("coverage")
    reason = one("reason")
    return CoverageInfo(
        coverage=cov.get("reference") if isinstance(cov, dict) else None,
        covered=one("covered"), pa_needed=one("pa-needed"),
        doc_needed=[str(v) for v in vals("doc-needed") if v],
        questionnaires=[str(v) for v in vals("questionnaire") if v],
        assertion_id=one("coverage-assertion-id"),
        reason=(reason.get("text") if isinstance(reason, dict) else None),
    )


# How a payer's CRD answers deviate from the IG, per payer (docs/phase3-findings.md). "strict" reads
# the IG literally: an absent pa-needed is unknown, and the case goes to a person.
CRD_PROFILES: dict[str, dict[str, str]] = {
    "strict": {},
    # The reference payer's CoverageExtensions helper drops pa-needed when the value is no-auth.
    # Read "covered, no pa-needed, no-doc, no questionnaire" as no-auth, and nothing looser.
    "davinci-br-payer": {"absent_pa_needed": "no-auth"},
}


def parse_crd_response(response: dict[str, Any], coverage_ref: str | None = None,
                       profile: str = "strict") -> CrdDecision:
    infos = [_parse_info(e) for e in _coverage_infos(response, [])]
    if coverage_ref:
        mine = [i for i in infos if i.coverage in (None, coverage_ref)]
        infos = mine or infos  # the payer may echo a different id; only filter when we can
    if not infos:
        return CrdDecision("unknown", why="no coverage-information in the CRD response")

    pa = {i.pa_needed for i in infos}
    covered = {i.covered for i in infos}
    qs = sorted({q for i in infos for q in i.questionnaires})
    ids = sorted({i.assertion_id for i in infos if i.assertion_id})
    if len(pa) > 1 or len(covered) > 1:
        return CrdDecision("unknown", qs, ids, f"conflicting coverage-information: pa={pa} covered={covered}", infos)
    [p], [c] = pa, covered
    implied = CRD_PROFILES[profile].get("absent_pa_needed")
    if (p is None and implied and c == "covered" and not qs
            and all(i.doc_needed == ["no-doc"] for i in infos)):
        return CrdDecision("no_pa", qs, ids, f"pa-needed absent, covered, no-doc: {implied} under the {profile} "
                           "profile", infos)
    if c == "not-covered":
        return CrdDecision("unknown", qs, ids, "payer says not covered: a human decides (ABN / alternatives)", infos)
    if p in ("auth-needed", "performpa", "conditional"):
        return CrdDecision("pa_needed", qs, ids, f"pa-needed={p}", infos)
    if p in ("no-auth", "satisfied") and c == "covered":
        return CrdDecision("no_pa", qs, ids, f"pa-needed={p}, covered={c}", infos)
    return CrdDecision("unknown", qs, ids, f"unrecognised combination pa-needed={p} covered={c}", infos)


class CrdClient:
    def __init__(self, http: PayerHttp) -> None:
        self.http = http

    def order_sign(self, request: dict[str, Any]) -> dict[str, Any]:
        return self.http.post_json(SERVICE_PATH, request, content_type="application/json")

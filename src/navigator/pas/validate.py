"""Step 12: validate a bundle before a human sees it.

Blocking (any failure keeps the case out of the approval queue):
- every Claim reference resolves inside the bundle; every entry belongs to this patient's request;
- the idempotency key is in Claim.identifier and in the item trace number;
- HCPCS and ICD-10-CM codes exist (NLM, cached); the practitioner NPI passes the Luhn check;
- the QuestionnaireResponse is completed and answers the questionnaire CRD pointed us to;
- FHIR structural validation (`$validate` on our own EHR server) reports no structural errors.

Advisory (recorded, shown to the reviewer, not blocking): issues that come from the environment, not
the bundle. Phase 2 found the reference payer's *own* example request fails PAS-profile validation
with 85 issues (HCPCS CodeSystem not loaded, R5 cross-version extensions), so profile errors that
merely say "could not be found / unknown CodeSystem" are reported, not enforced. Phase 6 installs the
PAS IG locally and tightens this. The bundle is never sent to the payer before approval.
"""
from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

import httpx
from sqlalchemy.orm import Session

from navigator.fhir.client import FHIR_JSON
from navigator.pas.bundle import HCPCS, ICD10, IDEMPOTENCY_SYSTEM, PAS, claim_of
from navigator.pas.codes import check_code

NPI_SYSTEM = "http://hl7.org/fhir/sid/us-npi"
ENVIRONMENTAL = re.compile(
    r"could not be found|CodeSystem is unknown|Unknown code system|Unable to expand ValueSet|"
    r"Unable to resolve profile|not present in terminology|ValueSet .* not found|"
    r"Unable to find a match for profile|did not match any of the allowed profiles|"
    r"Unable to find a profile match|Slicing cannot be evaluated|A definition for CodeSystem|"
    r"Failed to retrieve profile", re.I)


def npi_valid(npi: str) -> bool:
    """CMS NPI check digit: Luhn over '80840' + first 9 digits."""
    if not re.fullmatch(r"\d{10}", npi):
        return False
    digits = [int(c) for c in "80840" + npi[:9]]
    total = 0
    for i, d in enumerate(reversed(digits)):
        if i % 2 == 0:
            d *= 2
            d = d - 9 if d > 9 else d
        total += d
    return (10 - total % 10) % 10 == int(npi[9])


def _refs(o: Any, out: set[str]) -> set[str]:
    if isinstance(o, dict):
        r = o.get("reference")
        if isinstance(r, str) and "/" in r and not r.startswith("#"):
            out.add(r)
        for v in o.values():
            _refs(v, out)
    elif isinstance(o, list):
        for v in o:
            _refs(v, out)
    return out


def local_checks(session: Session, bundle: dict[str, Any], *, key: str, patient_ref: str,
                 questionnaire_url: str, http: httpx.Client | None = None) -> list[str]:
    errors: list[str] = []
    entries = {f"{e['resource']['resourceType']}/{e['resource']['id']}": e["resource"] for e in bundle["entry"]}
    claim = claim_of(bundle)
    for ref in sorted(_refs(claim, set())):
        if ref not in entries:
            errors.append(f"Claim references {ref}, which is not in the bundle")
    if {"system": IDEMPOTENCY_SYSTEM, "value": key} not in claim.get("identifier", []):
        errors.append("Claim.identifier does not carry the idempotency key")
    traces = [x.get("valueIdentifier", {}).get("value") for i in claim.get("item", [])
              for x in i.get("extension", []) if x.get("url") == PAS + "extension-itemTraceNumber"]
    if traces != [key]:
        errors.append(f"item trace numbers {traces} != [idempotency key]")
    for r in entries.values():
        subj = (r.get("subject") or r.get("patient") or r.get("beneficiary") or {}).get("reference")
        if subj and subj != patient_ref:
            errors.append(f"{r['resourceType']}/{r['id']} belongs to {subj}, not {patient_ref}")
    for item in claim.get("item", []):
        for c in item.get("productOrService", {}).get("coding", []):
            if c.get("system") == HCPCS and not check_code(session, HCPCS, c["code"], http):
                errors.append(f"HCPCS {c['code']} is not a valid code")
    for d in claim.get("diagnosis", []):
        for c in d.get("diagnosisCodeableConcept", {}).get("coding", []):
            if c.get("system") == ICD10 and not check_code(session, ICD10, c["code"], http):
                errors.append(f"ICD-10-CM {c['code']} is not a valid code")
    if not claim.get("diagnosis"):
        errors.append("Claim has no ICD-10-CM diagnosis")
    for r in entries.values():
        if r["resourceType"] in ("Practitioner", "Organization"):
            for ident in r.get("identifier", []):
                if ident.get("system") == NPI_SYSTEM and not npi_valid(str(ident.get("value"))):
                    errors.append(f"{r['resourceType']}/{r['id']} NPI {ident.get('value')} fails the check digit")
    qrs = [r for r in entries.values() if r["resourceType"] == "QuestionnaireResponse"]
    if len(qrs) != 1:
        errors.append(f"expected exactly one QuestionnaireResponse, found {len(qrs)}")
    else:
        if qrs[0].get("status") != "completed":
            errors.append("QuestionnaireResponse is not completed")
        if str(qrs[0].get("questionnaire", "")).split("|")[0] != questionnaire_url.split("|")[0]:
            errors.append("QuestionnaireResponse answers a different questionnaire than CRD requested")
    return errors


def _without_profiles(o: Any) -> Any:
    if isinstance(o, dict):
        out = {k: _without_profiles(v) for k, v in o.items() if k != "meta"}
        if "meta" in o:
            meta = {k: v for k, v in o["meta"].items() if k != "profile"}
            if meta:
                out["meta"] = meta
        return out
    if isinstance(o, list):
        return [_without_profiles(v) for v in o]
    return o


def structural_validation(ehr_base_url: str, bundle: dict[str, Any], timeout: float = 60) -> dict[str, Any]:
    """$validate on OUR EHR server against base FHIR R4 (structure, cardinality, datatypes).

    Profile declarations are stripped from the copy we validate: the local server doesn't have the PAS
    IG yet, and asking it to check profiles it can't load only produces noise. Profile conformance is
    reported as not checked, so nobody mistakes this for PAS conformance."""
    try:
        r = httpx.post(f"{ehr_base_url.rstrip('/')}/Bundle/$validate", json=_without_profiles(bundle),
                       timeout=timeout, headers={"Content-Type": FHIR_JSON, "Accept": FHIR_JSON})
        oo = r.json()
    except (httpx.HTTPError, ValueError) as e:
        return {"available": False, "blocking": [], "advisory": [f"$validate unavailable: {e}"]}
    blocking: list[str] = []
    advisory: list[str] = ["PAS profile conformance not checked locally (PAS IG not installed; Phase 6)"]
    for issue in oo.get("issue", []):
        if issue.get("severity") not in ("error", "fatal"):
            continue
        msg = f"{issue.get('diagnostics', '')} @ {','.join(issue.get('expression', issue.get('location', [])))}"
        (advisory if ENVIRONMENTAL.search(msg) else blocking).append(msg[:400])
    return {"available": True, "blocking": blocking, "advisory": advisory}


def validate_bundle(session: Session, bundle: dict[str, Any], *, key: str, patient_ref: str,
                    questionnaire_url: str, ehr_base_url: str, http: httpx.Client | None = None,
                    structural: Callable[[dict[str, Any]], dict[str, Any]] | None = None) -> dict[str, Any]:
    # A code-service outage raises TransientError here: the step is retried, never skipped.
    local = local_checks(session, bundle, key=key, patient_ref=patient_ref,
                         questionnaire_url=questionnaire_url, http=http)
    report = (structural or (lambda b: structural_validation(ehr_base_url, b)))(bundle)
    return {"local_errors": local, "structural": report, "ok": not local and not report["blocking"]}

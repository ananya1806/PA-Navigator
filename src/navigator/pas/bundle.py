"""Step 11: assemble the PAS request bundle (minimum necessary: only what the claim references).

The idempotency key is derived from (case, bundle version) and written into Claim.identifier AND the
item trace number *before* the bundle is hashed. So the key is part of what the human approves, a
changed bundle gets a new key, and the payer echoes the trace back so we can recognise our own claim
in $inquire results.
"""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from navigator.docs.questionnaire import build_response_items

NAMESPACE = uuid.UUID("6f1d3c0e-7a51-4c8e-9a43-2b8f0e5d9c11")  # fixed: keys must be reproducible
PAS = "http://hl7.org/fhir/us/davinci-pas/StructureDefinition/"
IDEMPOTENCY_SYSTEM = "urn:pa-navigator:idempotency-key"
ITEM_TRACE_SYSTEM = "urn:pa-navigator:item-trace"
HCPCS = "http://www.cms.gov/Medicare/Coding/HCPCSReleaseCodeSets"
ICD10 = "http://hl7.org/fhir/sid/icd-10-cm"
X12 = "https://codesystem.x12.org/005010/"


def idempotency_key(case_id: uuid.UUID, version: int) -> str:
    return str(uuid.uuid5(NAMESPACE, f"{case_id}:{version}"))


DTR = "http://hl7.org/fhir/us/davinci-dtr/StructureDefinition/"
ORIGIN_SYSTEM = "http://hl7.org/fhir/us/davinci-dtr/CodeSystem/temp"       # auto | override | manual
# CRD 2.2.1 moved the document-reason codes here (from CodeSystem/temp); Inferno validates against it.
DOC_REASON_SYSTEM = "http://hl7.org/fhir/us/davinci-crd/CodeSystem/coverage-information-codes"


def answer_origin(method: str, status: str) -> str:
    """DTR information-origin for one answer. `auto`: filled by the payer's CQL and unchanged.
    `override`: CQL-filled, then changed by a person. `manual`: everything else, including answers our
    models drafted from notes: a clinician reviewed them (decisive ones individually) and attested to
    the bundle. DTR has no code for "drafted by software from free text"; manual is the closest."""
    if method == "cql":
        return "override" if status == "edited" else "auto"
    return "manual"


def _with_origin(items: list[dict[str, Any]], origins: dict[str, str]) -> list[dict[str, Any]]:
    out = []
    for it in items:
        it = dict(it)
        if "item" in it:
            it["item"] = _with_origin(it["item"], origins)
        if "answer" in it:
            source = origins.get(it["linkId"], "manual")
            it["answer"] = [{**a, "extension": [*a.get("extension", []), {
                "url": DTR + "information-origin",
                "extension": [{"url": "source", "valueCode": source}]}]} for a in it["answer"]]
        out.append(it)
    return out


def build_questionnaire_response(*, qr_id: str, questionnaire: dict[str, Any], answers: dict[str, list[dict[str, Any]]],
                                 patient_ref: str, author_ref: str, coverage_ref: str, now: datetime,
                                 order_ref: str | None = None,
                                 origins: dict[str, str] | None = None) -> dict[str, Any]:
    """A DTR QuestionnaireResponse (dtr-questionnaireresponse): what it answers (qr-context: the order
    and the coverage), why (intendedUse: include with the PA request), and where each answer came from
    (information-origin). Inferno's PAS client suite (Phase 6) found the first version had none of the
    three."""
    canonical = questionnaire["url"] + (f"|{questionnaire['version']}" if questionnaire.get("version") else "")
    context = [r for r in (order_ref, coverage_ref) if r]
    return {
        "resourceType": "QuestionnaireResponse", "id": qr_id,
        "meta": {"profile": [DTR + "dtr-questionnaireresponse"]},
        "extension": [
            *({"url": DTR + "qr-context", "valueReference": {"reference": r}} for r in context),
            {"url": DTR + "intendedUse", "valueCodeableConcept": {"coding": [
                {"system": DOC_REASON_SYSTEM, "code": "withpa", "display": "Include in prior authorization"}]}},
        ],
        "questionnaire": canonical, "status": "completed",
        "subject": {"reference": patient_ref}, "authored": now.isoformat(timespec="seconds"),
        "author": {"reference": author_ref},
        "item": _with_origin(build_response_items(questionnaire.get("item", []), answers), origins or {}),
    }


def _ref(r: dict[str, Any]) -> str:
    return f"{r['resourceType']}/{r['id']}"


def _icd10(order: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for cc in order.get("reasonCode", []):
        for c in cc.get("coding", []):
            if c.get("system") == ICD10 and c.get("code"):
                coding = {"system": ICD10, "code": c["code"]}
                if c.get("display"):
                    coding["display"] = c["display"]
                out.append(coding)
    return out


V2_0203 = "http://terminology.hl7.org/CodeSystem/v2-0203"
MEMBER_ID_SYSTEM = "urn:pa-navigator:payer-member-id"


def with_member_id(patient: dict[str, Any], coverage: dict[str, Any]) -> dict[str, Any]:
    """The patient as the payer knows them: with the member number from the Coverage, typed MB (PAS
    Beneficiary). Found in Phase 5's chaos run: br-payer's $inquire refuses a bundle without it, which
    broke query-before-retry against the real payer (the test fake never checked)."""
    member = coverage.get("subscriberId") or next(
        (i.get("value") for i in coverage.get("identifier", []) or [] if i.get("value")), None)
    ids = list(patient.get("identifier", []) or [])
    has_mb = any(c.get("code") == "MB" for i in ids for c in (i.get("type") or {}).get("coding", []))
    if not member or has_mb:
        return patient
    ids.append({"type": {"coding": [{"system": V2_0203, "code": "MB", "display": "Member Number"}]},
                "system": MEMBER_ID_SYSTEM, "value": str(member)})
    return {**patient, "identifier": ids}


def coverage_with_member_id(coverage: dict[str, Any]) -> dict[str, Any]:
    """The Coverage with its member number as an MB-typed identifier, not only `subscriberId`.
    br-payer's $inquire matches through it: without it, no inquiry ever found our claim, and a lost
    $submit response became a duplicate claim (Phase 5, chaos scenario 2)."""
    ids = list(coverage.get("identifier", []) or [])
    if not coverage.get("subscriberId") or any(
            c.get("code") == "MB" for i in ids for c in (i.get("type") or {}).get("coding", [])):
        return coverage
    ids.append({"type": {"coding": [{"system": V2_0203, "code": "MB", "display": "Member Number"}]},
                "system": MEMBER_ID_SYSTEM, "value": str(coverage["subscriberId"])})
    return {**coverage, "identifier": ids}


def build_pas_bundle(*, case_id: uuid.UUID, version: int, base_url: str, now: datetime,
                     order: dict[str, Any], patient: dict[str, Any], coverage: dict[str, Any],
                     payer_org: dict[str, Any], clinic_org: dict[str, Any], practitioner_role: dict[str, Any],
                     practitioner: dict[str, Any] | None, questionnaire_response: dict[str, Any],
                     service_code: str, expedited: bool) -> dict[str, Any]:
    key = idempotency_key(case_id, version)
    diagnoses = _icd10(order)
    claim: dict[str, Any] = {
        "resourceType": "Claim", "id": f"pa-{key[:8]}-v{version}",
        "meta": {"profile": [PAS + "profile-claim"]},
        "identifier": [{"system": IDEMPOTENCY_SYSTEM, "value": key}],
        "status": "active",
        "type": {"coding": [{"system": "http://terminology.hl7.org/CodeSystem/claim-type", "code": "professional"}]},
        "use": "preauthorization",
        "patient": {"reference": _ref(patient)},
        "created": now.isoformat(timespec="seconds"),
        "insurer": {"reference": _ref(payer_org)},
        "provider": {"reference": _ref(clinic_org)},
        "priority": {"coding": [{"system": "http://terminology.hl7.org/CodeSystem/processpriority",
                                 "code": "stat" if expedited else "normal"}]},
        "careTeam": [{"extension": [{"url": PAS + "extension-careTeamClaimScope", "valueBoolean": True}],
                      "sequence": 1, "provider": {"reference": _ref(practitioner_role)}}],
        "diagnosis": [{"sequence": i + 1, "diagnosisCodeableConcept": {"coding": [c]}}
                      for i, c in enumerate(diagnoses)],
        "insurance": [{"sequence": 1, "focal": True, "coverage": {"reference": _ref(coverage)}}],
        "supportingInfo": [{
            "sequence": 1,
            "category": {"coding": [{"system": "http://hl7.org/us/davinci-pas/CodeSystem/PASSupportingInfoType",
                                     "code": "additionalInformation"}]},
            "valueReference": {"reference": _ref(questionnaire_response)}}],
        "item": [{
            "extension": [
                {"url": PAS + "extension-certificationType",
                 "valueCodeableConcept": {"coding": [{"system": X12 + "1322", "code": "I", "display": "Initial"}]}},
                {"url": PAS + "extension-serviceItemRequestType",
                 "valueCodeableConcept": {"coding": [{"system": X12 + "1525", "code": "HS"}]}},
                {"url": PAS + "extension-itemTraceNumber",
                 "valueIdentifier": {"system": ITEM_TRACE_SYSTEM, "value": key}},
                {"url": PAS + "extension-requestedService", "valueReference": {"reference": _ref(order)}},
            ],
            "sequence": 1, "careTeamSequence": [1],
            "diagnosisSequence": [i + 1 for i in range(len(diagnoses))] or None,
            "category": {"coding": [{"system": X12 + "1365", "code": "18", "display": "DME Rental"}]},
            "productOrService": {"coding": [{"system": HCPCS, "code": service_code}]},
            "locationCodeableConcept": {"coding": [{
                "system": "https://www.cms.gov/Medicare/Coding/place-of-service-codes/Place_of_Service_Code_Set",
                "code": "12", "display": "Home"}]},
        }],
    }
    claim["item"][0] = {k: v for k, v in claim["item"][0].items() if v is not None}
    if not claim["diagnosis"]:
        del claim["diagnosis"]
    patient, coverage = with_member_id(patient, coverage), coverage_with_member_id(coverage)
    resources = [claim, patient, payer_org, clinic_org, coverage, practitioner_role,
                 *([practitioner] if practitioner else []), order, questionnaire_response]
    return {
        "resourceType": "Bundle",
        "meta": {"profile": [PAS + "profile-pas-request-bundle"]},
        "identifier": {"system": "urn:pa-navigator:submitter-transaction",
                       "value": str(uuid.uuid5(NAMESPACE, f"bundle:{key}"))},
        "type": "collection",
        "timestamp": now.isoformat(timespec="seconds"),
        "entry": [{"fullUrl": f"{base_url.rstrip('/')}/{_ref(r)}", "resource": r} for r in resources],
    }


def claim_of(bundle: dict[str, Any]) -> dict[str, Any]:
    return next(e["resource"] for e in bundle["entry"] if e["resource"]["resourceType"] == "Claim")

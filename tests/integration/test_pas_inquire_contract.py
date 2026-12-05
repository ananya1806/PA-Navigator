"""Contract with the live reference payer: an $inquire for a bundle we submitted finds that claim again.

Query-before-retry (Commit Service) depends on it. br-payer matches an inquiry on the Coverage's
MB-typed member identifier, the patient's MB identifier (required, or it's a 400), the provider's NPI,
the insurer's NPI and the item trace number. Phase 5's chaos run found our bundles lacked the
Coverage identifier and the insurer NPI, so no inquiry ever matched and a lost $submit response
became a duplicate claim. Skipped when the payer isn't running.
"""
from __future__ import annotations

import copy
import json
import uuid
from pathlib import Path

import httpx
import pytest

from navigator.config import Settings
from navigator.payer.pas import parse_claim_response, unwrap_inquiry

FX = Path(__file__).resolve().parents[1] / "fixtures/payer/home-oxygen-therapy"
H = {"Content-Type": "application/fhir+json"}
pytestmark = pytest.mark.integration


def payer() -> str:
    url = Settings().payer_base_url
    try:
        httpx.get(f"{url}/fhir/metadata", timeout=3).raise_for_status()
    except httpx.HTTPError:
        pytest.skip("reference payer not running (make up-payer)")
    return url


def our_shape(bundle: dict, trace: str) -> dict:
    """The payer's example, with our identifier systems and a fresh trace number."""
    b = copy.deepcopy(bundle)
    for e in b["entry"]:
        r = e["resource"]
        if r["resourceType"] == "Claim":
            for x in r["item"][0]["extension"]:
                if "valueIdentifier" in x:
                    x["valueIdentifier"] = {"system": "urn:pa-navigator:item-trace", "value": trace}
        if r["resourceType"] == "Patient":
            r["identifier"] = [{"type": {"coding": [{"system": "http://terminology.hl7.org/CodeSystem/v2-0203",
                                                     "code": "MB"}]},
                                "system": "urn:pa-navigator:payer-member-id", "value": "MBRCONTRACT1"}]
    return b


def test_inquiry_finds_our_own_submission() -> None:
    url = payer()
    trace = str(uuid.uuid4())
    sub = our_shape(json.loads((FX / "pas-initial.request.json").read_text()), trace)
    assert httpx.post(f"{url}/fhir/Claim/$submit", json=sub, headers=H, timeout=90).status_code == 200
    inq = our_shape(json.loads((FX / "pas-inquiry.request.json").read_text()), trace)
    found = httpx.post(f"{url}/fhir/Claim/$inquire", json=inq, headers=H, timeout=90).json()
    assert parse_claim_response(unwrap_inquiry(found), trace, "davinci-br-payer").matched


def test_inquiry_without_an_insurer_npi_finds_nothing() -> None:
    """Documents the payer's rule that caused the duplicate: no insurer NPI, no match."""
    url = payer()
    trace = str(uuid.uuid4())
    sub = our_shape(json.loads((FX / "pas-initial.request.json").read_text()), trace)
    httpx.post(f"{url}/fhir/Claim/$submit", json=sub, headers=H, timeout=90)
    inq = our_shape(json.loads((FX / "pas-inquiry.request.json").read_text()), trace)
    for e in inq["entry"]:
        if e["resource"].get("id") == "InsurerExample":
            e["resource"]["identifier"] = [{"system": "urn:oid:2.16.840.1.113883.6.300", "value": "00001"}]
    found = httpx.post(f"{url}/fhir/Claim/$inquire", json=inq, headers=H, timeout=90).json()
    assert not parse_claim_response(unwrap_inquiry(found), trace, "davinci-br-payer").matched


def test_inquiry_without_the_coverage_member_identifier_finds_nothing() -> None:
    """The second half of the duplicate-claim bug: `subscriberId` alone doesn't match."""
    url = payer()
    trace = str(uuid.uuid4())

    def no_cov_id(b: dict) -> dict:
        for e in b["entry"]:
            if e["resource"]["resourceType"] == "Coverage":
                e["resource"].pop("identifier", None)
        return b

    sub = no_cov_id(our_shape(json.loads((FX / "pas-initial.request.json").read_text()), trace))
    httpx.post(f"{url}/fhir/Claim/$submit", json=sub, headers=H, timeout=90)
    inq = no_cov_id(our_shape(json.loads((FX / "pas-inquiry.request.json").read_text()), trace))
    found = httpx.post(f"{url}/fhir/Claim/$inquire", json=inq, headers=H, timeout=90).json()
    assert not parse_claim_response(unwrap_inquiry(found), trace, "davinci-br-payer").matched

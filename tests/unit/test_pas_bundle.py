import uuid

from navigator.pas.bundle import idempotency_key
from navigator.pas.validate import _without_profiles, npi_valid


def test_idempotency_key_is_stable_per_case_and_version() -> None:
    c = uuid.UUID(int=7)
    assert idempotency_key(c, 1) == idempotency_key(c, 1)
    assert idempotency_key(c, 1) != idempotency_key(c, 2)
    assert idempotency_key(c, 1) != idempotency_key(uuid.UUID(int=8), 1)


def test_npi_check_digit() -> None:
    assert npi_valid("1234567893")      # CMS's published example
    assert not npi_valid("1234567890")
    assert not npi_valid("123456789")


def test_profiles_are_stripped_only_from_the_validation_copy() -> None:
    b = {"resourceType": "Bundle", "meta": {"profile": ["x"], "tag": [{"code": "t"}]},
         "entry": [{"resource": {"resourceType": "Claim", "meta": {"profile": ["y"]}}}]}
    out = _without_profiles(b)
    assert out["meta"] == {"tag": [{"code": "t"}]} and "meta" not in out["entry"][0]["resource"]
    assert b["meta"]["profile"] == ["x"]  # the stored bundle is untouched


def test_patient_carries_the_member_id_from_coverage() -> None:
    from navigator.pas.bundle import with_member_id
    p = {"resourceType": "Patient", "id": "p1", "identifier": [{"system": "urn:mrn", "value": "000123"}]}
    out = with_member_id(p, {"resourceType": "Coverage", "subscriberId": "MBR123"})
    mb = [i for i in out["identifier"] if i.get("type", {}).get("coding", [{}])[0].get("code") == "MB"]
    assert mb and mb[0]["value"] == "MBR123" and len(out["identifier"]) == 2
    assert p["identifier"] == [{"system": "urn:mrn", "value": "000123"}]   # the EHR's copy is untouched
    assert with_member_id(out, {"subscriberId": "MBR123"}) == out            # idempotent
    assert with_member_id(p, {"resourceType": "Coverage"}) == p              # nothing to add


def test_coverage_carries_the_member_id_as_an_identifier() -> None:
    from navigator.pas.bundle import coverage_with_member_id
    c = {"resourceType": "Coverage", "id": "c1", "subscriberId": "MBR123"}
    out = coverage_with_member_id(c)
    assert out["identifier"][0]["value"] == "MBR123" and out["identifier"][0]["type"]["coding"][0]["code"] == "MB"
    assert "identifier" not in c and coverage_with_member_id(out) == out


def test_questionnaire_response_meets_the_dtr_profile() -> None:
    """What Inferno's PAS client suite checks: qr-context (order + coverage), intendedUse, and an
    information-origin on every answer that says how the answer came to be."""
    from datetime import UTC, datetime

    from navigator.pas.bundle import DTR, answer_origin, build_questionnaire_response

    q = {"url": "http://example.org/Questionnaire/q", "version": "1", "item": [
        {"linkId": "g", "type": "group",
         "item": [{"linkId": "a", "type": "decimal"}, {"linkId": "b", "type": "boolean"}]}]}
    qr = build_questionnaire_response(
        qr_id="qr1", questionnaire=q, answers={"a": [{"valueDecimal": 86.0}], "b": [{"valueBoolean": True}]},
        patient_ref="Patient/p1", author_ref="PractitionerRole/r1", coverage_ref="Coverage/c1",
        now=datetime(2026, 12, 1, tzinfo=UTC), order_ref="DeviceRequest/o1",
        origins={"a": answer_origin("cql", "verified"), "b": answer_origin("llm", "verified")})
    ctx = [e["valueReference"]["reference"] for e in qr["extension"] if e["url"] == DTR + "qr-context"]
    assert ctx == ["DeviceRequest/o1", "Coverage/c1"]
    [use] = [e for e in qr["extension"] if e["url"] == DTR + "intendedUse"]
    assert use["valueCodeableConcept"]["coding"][0]["code"] == "withpa"
    origin = {i["linkId"]: i["answer"][0]["extension"][0]["extension"][0]["valueCode"] for i in qr["item"][0]["item"]}
    assert origin == {"a": "auto", "b": "manual"}
    assert answer_origin("cql", "edited") == "override"

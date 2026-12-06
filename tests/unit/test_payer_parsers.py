import copy
import json
from pathlib import Path

from navigator.payer.crd import parse_crd_response
from navigator.payer.dtr import parse_package
from navigator.payer.pas import parse_claim_response, unwrap_inquiry

FX = Path(__file__).resolve().parents[1] / "fixtures/payer/home-oxygen-therapy"
CRD = json.loads((FX / "crd-order-sign.response.json").read_text())


def _with(resp: dict, **values: str) -> dict:
    r = copy.deepcopy(resp)
    for e in r["systemActions"][0]["resource"]["extension"][0]["extension"]:
        if e["url"] in values:
            e["valueCode"] = values[e["url"]]
    return r


def test_recorded_crd_response_means_pa_needed_with_questionnaire() -> None:
    d = parse_crd_response(CRD, "Coverage/coverage-1")
    assert d.requirement == "pa_needed"
    assert d.questionnaires == ["http://example.org/fhir/Questionnaire/home-o2-std-questionnaire"]


def test_missing_coverage_information_is_unknown_never_no_pa() -> None:
    assert parse_crd_response({"cards": []}).requirement == "unknown"
    assert parse_crd_response({"cards": [{"summary": "No PA required"}]}).requirement == "unknown"


def test_no_auth_and_covered_is_no_pa() -> None:
    assert parse_crd_response(_with(CRD, **{"pa-needed": "no-auth"})).requirement == "no_pa"


def test_not_covered_goes_to_a_human() -> None:
    assert parse_crd_response(_with(CRD, covered="not-covered")).requirement == "unknown"


def test_conflicting_coverage_information_is_unknown() -> None:
    r = copy.deepcopy(CRD)
    r["systemActions"].append(_with(CRD, **{"pa-needed": "no-auth"})["systemActions"][0])
    d = parse_crd_response(r)
    assert d.requirement == "unknown" and "conflicting" in d.why


def test_dtr_package_yields_questionnaire_and_elm() -> None:
    pkg = parse_package(json.loads((FX / "dtr-canonical.response.json").read_text()),
                        "http://example.org/fhir/Questionnaire/home-o2-std-questionnaire")
    assert pkg.library_ids == {"http://example.org/fhir/Library/BasicPatientInfoPrepopulation|1.0.0":
                               "BasicPatientInfoPrepopulation"}


def test_pas_response_only_matches_our_trace() -> None:
    resp = json.loads((FX / "pas-initial.response.json").read_text())
    mine = parse_claim_response(resp, "home-oxygen-therapy-trace")
    assert mine.matched and mine.review_action == "A4" and mine.auth_number == "AUTH-PEND0002"
    other = parse_claim_response(resp, "a-different-claim")
    assert not other.matched and other.review_action is None


def test_inquire_response_is_unwrapped() -> None:
    resp = json.loads((FX / "pas-inquiry.response.json").read_text())
    assert unwrap_inquiry(resp)["resourceType"] == "Bundle"


def test_review_action_profiles_map_payer_codes_to_x12_meaning() -> None:
    from navigator.payer.pas import normalize_review_action as n

    assert n("A1", "Certified in total", "davinci-br-payer") == "A1"
    assert n("A2", "Not Certified", "davinci-br-payer") == "A3"     # the reference payer's denial
    assert n("A3", "Not Required", "davinci-br-payer") == "NA"
    assert n("A2", "Certified - partial", "davinci-br-payer") is None  # display contradicts the profile: escalate
    assert n("A2", "Certified - partial", "x12") == "A2"
    assert n("ZZ", None, "x12") is None


def test_br_payer_denial_fixture_parses_as_not_certified() -> None:
    import json

    from navigator.payer.pas import parse_claim_response

    fx = Path(__file__).resolve().parents[1] / "fixtures/payer/home-o2-medicare/pas-A3.response.json"
    bundle = json.loads(fx.read_text())
    cr = next(e["resource"] for e in bundle["entry"] if e["resource"]["resourceType"] == "ClaimResponse")
    trace = cr["item"][0]["extension"][0]["valueIdentifier"]["value"]
    d = parse_claim_response(bundle, trace, profile="davinci-br-payer")
    assert d.matched and d.review_action == "A3" and d.raw_actions == ["A2 Not Certified"]
    assert parse_claim_response(bundle, trace).review_action == "A2"  # read as plain X12 it would be wrong


def test_absent_pa_needed_is_no_auth_only_under_the_payer_profile() -> None:
    r = _with(CRD, **{"doc-needed": "no-doc"})
    for e in r["systemActions"][0]["resource"]["extension"][0]["extension"]:
        if e["url"] == "pa-needed":
            e["url"] = "dropped"
    r["systemActions"][0]["resource"]["extension"][0]["extension"] = [
        e for e in r["systemActions"][0]["resource"]["extension"][0]["extension"]
        if e["url"] not in ("dropped", "questionnaire")]
    assert parse_crd_response(r).requirement == "unknown"  # strict: a person decides
    assert parse_crd_response(r, profile="davinci-br-payer").requirement == "no_pa"
    with_q = _with(CRD, **{"doc-needed": "no-doc"})  # a questionnaire is still named: never no-PA
    for e in with_q["systemActions"][0]["resource"]["extension"][0]["extension"]:
        if e["url"] == "pa-needed":
            e["url"] = "dropped"
    assert parse_crd_response(with_q, profile="davinci-br-payer").requirement == "unknown"


def test_claim_response_identifying_our_key_by_identifier_is_ours() -> None:
    """Inferno's simulated payer echoes our key as ClaimResponse.identifier, not as the item trace."""
    from navigator.payer.pas import parse_claim_response

    pas = "http://hl7.org/fhir/us/davinci-pas/StructureDefinition/"
    a1 = {"system": "https://codesystem.x12.org/005010/306", "code": "A1", "display": "Certified in total"}

    def bundle(identifier: str) -> dict:
        action = {"url": pas + "extension-reviewAction", "extension": [
            {"url": pas + "extension-reviewActionCode", "valueCodeableConcept": {"coding": [a1]}}]}
        cr = {"resourceType": "ClaimResponse", "id": "cr1", "identifier": [{"value": identifier}],
              "item": [{"itemSequence": 1, "adjudication": [{"extension": [action]}]}]}
        return {"resourceType": "Bundle", "entry": [{"resource": cr}]}

    ours = parse_claim_response(bundle("key-123"), "key-123", "x12")
    assert ours.matched and ours.review_action == "A1"
    theirs = parse_claim_response(bundle("someone-elses-key"), "key-123", "x12")
    assert not theirs.matched and theirs.review_action is None

import pytest

from navigator.intake.handler import eligibility_reason, service_code
from tests.fakes import device_request

W = {"E0424", "E0431"}


def test_watched_active_order_is_eligible() -> None:
    assert eligibility_reason(device_request(), W) is None
    assert service_code(device_request()) == "E0424"


@pytest.mark.parametrize(("kwargs", "fragment"), [
    ({"status": "draft"}, "status=draft"),
    ({"status": "revoked"}, "status=revoked"),
    ({"intent": "proposal"}, "intent=proposal"),
    ({"code": "K0001"}, "not in watched"),
    ({"patient": "Group/g1"}, "not a Patient"),
])
def test_ineligible_orders_are_explained(kwargs: dict, fragment: str) -> None:
    reason = eligibility_reason(device_request(**kwargs), W)
    assert reason is not None and fragment in reason


def test_non_hcpcs_code_is_not_ours() -> None:
    o = device_request()
    o["codeCodeableConcept"]["coding"][0]["system"] = "http://snomed.info/sct"
    assert eligibility_reason(o, W) == "no HCPCS code"

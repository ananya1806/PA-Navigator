import httpx
import pytest
import respx

from navigator.errors import NotFoundError, PermanentError, TransientError
from navigator.fhir.client import FhirClient

BASE = "http://ehr.test/fhir"


@respx.mock
def test_transient_5xx_is_retried_then_succeeds() -> None:
    route = respx.get(f"{BASE}/Patient/1").mock(side_effect=[
        httpx.Response(503), httpx.Response(502), httpx.Response(200, json={"resourceType": "Patient", "id": "1"})])
    assert FhirClient(BASE).read("Patient", "1")["id"] == "1"
    assert route.call_count == 3


@respx.mock
def test_4xx_is_permanent_and_not_retried() -> None:
    oo = {"resourceType": "OperationOutcome"}
    route = respx.get(f"{BASE}/Patient/1").mock(return_value=httpx.Response(400, json=oo))
    with pytest.raises(PermanentError):
        FhirClient(BASE).read("Patient", "1")
    assert route.call_count == 1


@respx.mock
def test_404_is_not_found() -> None:
    respx.get(f"{BASE}/Patient/missing").mock(return_value=httpx.Response(404))
    with pytest.raises(NotFoundError):
        FhirClient(BASE).read("Patient", "missing")


@respx.mock
def test_timeouts_exhaust_retries_as_transient() -> None:
    route = respx.get(f"{BASE}/Patient/1").mock(side_effect=httpx.ReadTimeout("slow"))
    with pytest.raises(TransientError):
        FhirClient(BASE, max_attempts=3).read("Patient", "1")
    assert route.call_count == 3


@respx.mock
def test_search_follows_next_links_and_skips_includes() -> None:
    respx.get(f"{BASE}/Observation", params={"patient": "p1"}).mock(return_value=httpx.Response(200, json={
        "resourceType": "Bundle", "link": [{"relation": "next", "url": f"{BASE}/Observation?page=2"}],
        "entry": [{"resource": {"id": "a"}, "search": {"mode": "match"}},
                  {"resource": {"id": "inc"}, "search": {"mode": "include"}}]}))
    respx.get(f"{BASE}/Observation", params={"page": "2"}).mock(return_value=httpx.Response(200, json={
        "resourceType": "Bundle", "entry": [{"resource": {"id": "b"}}]}))
    assert [r["id"] for r in FhirClient(BASE).search("Observation", {"patient": "p1"})] == ["a", "b"]


@pytest.mark.parametrize("ref", ["http://evil/Patient/1", "#contained", "Patient", "Patient/1/_history/2"])
def test_read_ref_refuses_non_relative_references(ref: str) -> None:
    with pytest.raises(PermanentError):
        FhirClient(BASE).read_ref(ref)


def test_runtime_client_has_no_write_methods() -> None:
    client = FhirClient(BASE)
    assert not hasattr(client, "put") and not hasattr(client, "transaction")

"""Test doubles."""
from __future__ import annotations

import copy
from typing import Any

from navigator.errors import NotFoundError


class FakeEhr:
    """In-memory stand-in for the read-only FhirClient."""

    def __init__(self) -> None:
        self.resources: dict[str, dict[str, Any]] = {}
        self.reads = 0

    def upsert(self, resource: dict[str, Any]) -> dict[str, Any]:
        key = f"{resource['resourceType']}/{resource['id']}"
        prev = self.resources.get(key)
        version = int(prev["meta"]["versionId"]) + 1 if prev else 1
        r = copy.deepcopy(resource)
        r["meta"] = {"versionId": str(version)}
        self.resources[key] = r
        return r

    def delete(self, ref: str) -> None:
        self.resources.pop(ref, None)

    def read(self, resource_type: str, resource_id: str) -> dict[str, Any]:
        self.reads += 1
        key = f"{resource_type}/{resource_id}"
        if key not in self.resources:
            raise NotFoundError(key)
        return copy.deepcopy(self.resources[key])


def device_request(rid: str = "o1", code: str = "E0424", status: str = "active", intent: str = "order",
                   patient: str = "Patient/p1") -> dict[str, Any]:
    return {
        "resourceType": "DeviceRequest", "id": rid, "status": status, "intent": intent,
        "codeCodeableConcept": {"coding": [{"system": "http://www.cms.gov/Medicare/Coding/HCPCSReleaseCodeSets",
                                            "code": code}]},
        "subject": {"reference": patient}, "insurance": [{"reference": "Coverage/c1"}],
    }


class FakeEhrFull(FakeEhr):
    """FakeEhr plus the rest of the read-only FhirClient surface used by the workflow."""

    def __init__(self) -> None:
        super().__init__()
        self.searches: list[tuple[str, dict[str, str]]] = []

    def read_ref(self, reference: str) -> dict[str, Any]:
        rt, rid = reference.split("/")
        return self.read(rt, rid)

    def search(self, resource_type: str, params: dict[str, str], max_pages: int = 10) -> list[dict[str, Any]]:
        self.searches.append((resource_type, params))
        out = []
        for key, r in self.resources.items():
            if not key.startswith(resource_type + "/"):
                continue
            if (r.get("subject") or r.get("patient") or {}).get("reference") != params.get("patient"):
                continue
            if "code" in params:
                wanted = [x.partition("|") for x in params["code"].split(",")]
                codings = (r.get("code") or {}).get("coding", [])
                if not any(c.get("code") == code and (not system or c.get("system") == system)
                           for system, _, code in wanted for c in codings):
                    continue
            out.append(copy.deepcopy(r))
        return out[: int(params.get("_count", "100"))]


class FakeCql:
    def __init__(self, results: dict[str, Any] | None = None, fail: bool = False) -> None:
        self.results = results or {}
        self.fail = fail
        self.calls = 0

    def evaluate(self, libraries: list[dict[str, Any]], main: str, patient_bundle: dict[str, Any],
                 parameters: dict[str, Any] | None = None) -> dict[str, Any]:
        from navigator.errors import PermanentError

        self.calls += 1
        if self.fail:
            raise PermanentError("cql sidecar: evaluation error", 422)
        return dict(self.results)


class FakePayer:
    """CRD / DTR / PAS stand-in replaying the Phase 0 fixtures, with scripted PAS behaviour.

    pas_script: list of actions consumed by submit(): "A1" | "A3" | "A4" | "timeout" | "reject" |
    "timeout_after_store" (the payer stores the claim, then the response is lost) | "bad_request" (HTTP 400
    with an OperationOutcome) | "processing_error" (a ClaimResponse with error entries, nothing decided).
    inquire_script: list of "A1" | "A3" | "A4" | "none" | "other" consumed by inquire().

    Actions are the X12 306 meaning; the wire codes are what the reference payer actually sends
    (docs/phase3-findings.md): a denial arrives as code "A2" with display "Not Certified".
    """

    WIRE = {"A1": ("A1", "Certified in total"), "A3": ("A2", "Not Certified"), "A4": ("A4", "Pending")}

    def __init__(self, fixtures: Any, crd_response: dict[str, Any] | None = None,
                 pas_script: list[str] | None = None, inquire_script: list[str] | None = None) -> None:
        import json

        self.fx = fixtures
        self.crd_response = crd_response or json.loads((fixtures / "crd-order-sign.response.json").read_text())
        self.package = json.loads((fixtures / "dtr-canonical.response.json").read_text())
        self.pas_template = json.loads((fixtures / "pas-A1.response.json").read_text())
        self.pas_script = list(pas_script or ["A1"])
        self.inquire_script = list(inquire_script or [])
        self.crd_calls = self.dtr_calls = self.submits = self.inquiries = 0
        self.stored: dict[str, str] = {}  # trace -> action the payer has on file
        self.circuit_open = False         # PasClient.ready(): the breaker says the payer is down

    # CRD / DTR
    def order_sign(self, request: dict[str, Any]) -> dict[str, Any]:
        self.crd_calls += 1
        return copy.deepcopy(self.crd_response)

    def questionnaire_package(self, request: dict[str, Any]) -> dict[str, Any]:
        self.dtr_calls += 1
        return copy.deepcopy(self.package)

    # PAS
    def _response(self, trace: str, action: str) -> dict[str, Any]:
        from navigator.payer.pas import ITEM_TRACE, REVIEW_ACTION, REVIEW_ACTION_CODE

        b = copy.deepcopy(self.pas_template)
        cr = next(e["resource"] for e in b["entry"] if e["resource"]["resourceType"] == "ClaimResponse")
        cr["id"] = f"cr-{trace[:6]}-{action}"
        item = cr["item"][0]
        item["extension"] = [{"url": ITEM_TRACE, "valueIdentifier": {"value": trace}}]
        item["adjudication"] = [{"extension": [{"url": REVIEW_ACTION, "extension": [
            {"url": REVIEW_ACTION_CODE, "valueCodeableConcept": {"coding": [
                {"system": "https://codesystem.x12.org/005010/306", "code": self.WIRE[action][0],
                 "display": self.WIRE[action][1]}]}},
            {"url": "number", "valueString": f"AUTH-{action}-{trace[:4]}"}]}]}]
        return b

    @staticmethod
    def _trace(bundle: dict[str, Any]) -> str:
        from navigator.pas.bundle import claim_of
        from navigator.payer.pas import ITEM_TRACE

        claim = claim_of(bundle)
        return next(x["valueIdentifier"]["value"] for x in claim["item"][0]["extension"] if x["url"] == ITEM_TRACE)

    def ready(self) -> None:
        from navigator.errors import Unavailable

        if self.circuit_open:
            raise Unavailable("payer circuit open; $submit not sent", "payer", 30.0)

    def submit(self, bundle: dict[str, Any]) -> dict[str, Any]:
        from navigator.errors import PermanentError, TransientError

        self.submits += 1
        step = self.pas_script.pop(0)
        trace = self._trace(bundle)
        if step == "timeout":
            raise TransientError("POST /fhir/Claim/$submit: ReadTimeout")
        if step == "timeout_after_store":
            self.stored[trace] = "A1"
            raise TransientError("POST /fhir/Claim/$submit: ReadTimeout")
        if step == "reject":
            raise PermanentError("POST /fhir/Claim/$submit -> 422: OperationOutcome", 422)
        if step == "bad_request":
            raise PermanentError('POST /fhir/Claim/$submit -> 400: {"resourceType": "OperationOutcome", "issue": '
                                 '[{"severity": "error", "code": "required", '
                                 '"diagnostics": "Claim.insurance is missing"}]}', 400)
        if step == "processing_error":
            b = self._response(trace, "A1")
            cr = next(e["resource"] for e in b["entry"] if e["resource"]["resourceType"] == "ClaimResponse")
            for item in cr["item"]:
                item.pop("adjudication", None)
            cr["outcome"] = "error"
            cr["error"] = [{"itemSequence": 1, "code": {"coding": [
                {"system": "https://codesystem.x12.org/005010/901", "code": "57",
                 "display": "Invalid/Missing Date(s) of Service"}]}}]
            return b
        self.stored[trace] = step
        return self._response(trace, step)

    def inquire(self, bundle: dict[str, Any]) -> dict[str, Any]:
        self.inquiries += 1
        trace = self._trace(bundle)
        step = self.inquire_script.pop(0) if self.inquire_script else ("stored" if trace in self.stored else "none")
        if step == "none":
            return {"resourceType": "Bundle", "entry": []}
        if step == "other":  # query-by-example matched someone else's claim
            return self._response("some-other-claim-trace", "A1")
        return self._response(trace, self.stored[trace] if step == "stored" else step)


class ScriptedLlm:
    """Transport stand-in for the LLM gateway: answers by output schema, with no network.

    responders maps a schema name (ExtractedFacts, ProposedAnswers, CriteriaAssessment) to a function
    of the user message returning a dict (sent as JSON) or raw text (to test invalid output). The
    defaults extract nothing, map nothing, and assess every criterion as met citing the first
    retrieved chunk. `down` makes every call fail as a rate limit.
    """

    def __init__(self) -> None:
        import json

        def critic(user: str) -> dict[str, Any]:
            data = json.loads(user)
            first = data["policy"][0]["id"]
            return {"assessments": [{"criterion": c, "status": "met", "chunks": [first]} for c in data["criteria"]]}

        self.responders: dict[str, Any] = {
            "ExtractedFacts": lambda _u: {"facts": []},
            "ProposedAnswers": lambda _u: {"answers": []},
            "CriteriaAssessment": critic,
            "AppealDraft": lambda u: __import__("navigator.llm.offline", fromlist=["appeal"]).appeal(u),
        }
        self.calls: list[tuple[str, str]] = []  # (schema name, user message)
        self.down = False

    def chat(self, provider: Any, route: Any, messages: list[dict[str, str]], schema: dict[str, Any],
             schema_name: str) -> Any:
        import json

        from navigator.llm.gateway import Completion, RouteUnavailable

        self.calls.append((schema_name, messages[1]["content"]))
        if self.down:
            raise RouteUnavailable(f"{route.alias}: HTTP 429")
        out = self.responders[schema_name](messages[1]["content"])
        return Completion(out if isinstance(out, str) else json.dumps(out), route.model, 400, 60)

    def called(self, schema_name: str) -> list[str]:
        return [u for n, u in self.calls if n == schema_name]


def fake_gateway(factory: Any, transport: ScriptedLlm, mode: str = "live") -> Any:
    from navigator.llm.gateway import GatewayConfig, LlmGateway, Provider

    config = GatewayConfig(mode=mode, routes={"default": ["fake/model-a"]},
                           providers={"fake": Provider("http://llm.test/v1", "test-key", "json_schema")},
                           prices={"model-a": (0.1, 0.4)})
    return LlmGateway(config, factory, transport)

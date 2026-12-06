"""Fixtures for running the whole case workflow in-process against fakes (no network)."""
from __future__ import annotations

import base64
import json
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select, text
from sqlalchemy.orm import Session, sessionmaker

from navigator.config import Settings
from navigator.db.models import Approval, Case, CaseEvent
from navigator.gateway.policy import default_policy
from navigator.gateway.tools import ToolGateway
from navigator.governance import LlmGuard
from navigator.llm.gateway import LlmGateway
from navigator.policy.load import load_policies
from navigator.workflow.nodes import Deps
from navigator.workflow.runner import CaseRunner
from navigator.workflow.transitions import latest_bundle
from tests.conftest import TEST_DB_URL
from tests.fakes import FakeCql, FakeEhrFull, FakePayer, ScriptedLlm, fake_gateway

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures/payer/home-o2-medicare"
HCPCS = "http://www.cms.gov/Medicare/Coding/HCPCSReleaseCodeSets"
CONTEXT = "http://pa-navigator.example/CodeSystem/measurement-context"
# What the payer's prepopulation CQL returns for this patient (checked against the real CQL in the sidecar).
CQL_RESULTS = {"Diagnosis": "J44.9", "TestKind": "spo2", "TestValue": 86.0, "TestDate": "2026-11-20",
               "TestContext": "rest", "TestRoomAir": True}
NOTE = ("Pulmonary follow-up, Ann Lee (MRN 000123). COPD with worsening dyspnea on exertion.\n"
        "Resting SpO2 86% on room air today, ordered and reviewed by me in clinic.\n"
        "No dependent edema. Plan: home oxygen 2 L/min.\n")


def note(text: str, nid: str = "n1", when: str = "2026-11-20") -> dict[str, Any]:
    return {"resourceType": "DocumentReference", "id": nid, "status": "current",
            "subject": {"reference": "Patient/p1"}, "date": f"{when}T10:00:00Z",
            "type": {"coding": [{"system": "http://loinc.org", "code": "11506-3"}]},
            "content": [{"attachment": {"contentType": "text/plain; charset=utf-8",
                                        "data": base64.b64encode(text.encode()).decode()}}]}


def seed_ehr() -> FakeEhrFull:
    ehr = FakeEhrFull()
    for r in [
        {"resourceType": "Patient", "id": "p1", "name": [{"family": "Lee", "given": ["Ann", "Beth"]}],
         "identifier": [{"system": "urn:example:mrn", "value": "000123"}],
         "gender": "female", "birthDate": "1950-01-02"},
        {"resourceType": "Organization", "id": "payer1", "name": "Example Health Plan",
         "identifier": [{"system": "urn:oid:2.16.840.1.113883.6.300", "value": "00001"}]},
        {"resourceType": "Organization", "id": "nav-clinic-1", "name": "Riverside Pulmonary Clinic"},
        {"resourceType": "Coverage", "id": "c1", "status": "active", "beneficiary": {"reference": "Patient/p1"},
         "payor": [{"reference": "Organization/payer1"}]},
        {"resourceType": "Practitioner", "id": "prac1",
         "identifier": [{"system": "http://hl7.org/fhir/sid/us-npi", "value": "1234567893"}]},
        {"resourceType": "PractitionerRole", "id": "role1", "practitioner": {"reference": "Practitioner/prac1"},
         "organization": {"reference": "Organization/nav-clinic-1"}},
        {"resourceType": "DeviceRequest", "id": "o1", "status": "active", "intent": "order",
         "codeCodeableConcept": {"coding": [{"system": HCPCS, "code": "E0424"}]},
         "subject": {"reference": "Patient/p1"}, "requester": {"reference": "PractitionerRole/role1"},
         "insurance": [{"reference": "Coverage/c1"}], "authoredOn": "2026-12-01",
         "reasonCode": [{"coding": [{"system": "http://hl7.org/fhir/sid/icd-10-cm", "code": "J44.9"}]}]},
        {"resourceType": "Observation", "id": "spo2-1", "status": "final", "subject": {"reference": "Patient/p1"},
         "code": {"coding": [{"system": "http://loinc.org", "code": "59408-5"}]},
         "effectiveDateTime": "2026-11-20T10:00:00Z",
         "valueQuantity": {"value": 86.0, "unit": "%", "code": "%"},
         "component": [{"code": {"text": "measurement context"},
                        "valueCodeableConcept": {"coding": [{"system": CONTEXT, "code": "rest"}]}}]},
        note(NOTE),
    ]:
        ehr.upsert(r)
    return ehr


def crd_response() -> dict[str, Any]:
    """The recorded CRD answer, pointed at this harness's Coverage."""
    resp = json.loads((FIXTURES / "crd-order-sign.response.json").read_text())
    for ext in resp["systemActions"][0]["resource"]["extension"][0]["extension"]:
        if ext["url"] == "coverage":
            ext["valueReference"]["reference"] = "Coverage/c1"
    return resp


def fact(fact_type: str, quote: str, **kw: Any) -> dict[str, Any]:
    return {"fact_type": fact_type, "quote": quote, **kw}


def answer(link_id: str, facts: list[str], **value: Any) -> dict[str, Any]:
    return {"link_id": link_id, "facts": facts, "confidence": 0.9, **value}


@dataclass
class Harness:
    factory: sessionmaker[Session]
    ehr: FakeEhrFull
    payer: FakePayer
    cql: FakeCql
    llm: ScriptedLlm
    gateway: LlmGateway
    settings: Settings
    runner: CaseRunner

    def new_case(self) -> uuid.UUID:
        cid = uuid.uuid4()
        with self.factory() as s, s.begin():
            s.add(Case(id=cid, order_ref=f"DeviceRequest/o1-{cid.hex[:6]}", order_version="1",
                       patient_ref="Patient/p1", coverage_ref="Coverage/c1", service_code="E0424",
                       status="RECEIVED"))
        # the order_ref is unique per case; point it at the one order the fake EHR holds
        with self.factory() as s, s.begin():
            s.execute(text("UPDATE cases SET order_ref = 'DeviceRequest/o1' WHERE id = :id"), {"id": cid})
        return cid

    def status(self, cid: uuid.UUID) -> str:
        with self.factory() as s:
            return s.get(Case, cid).status  # type: ignore[union-attr]

    def last_event_reason(self, cid: uuid.UUID) -> str:
        with self.factory() as s:
            q = select(CaseEvent.reason).where(CaseEvent.case_id == cid).order_by(CaseEvent.id.desc()).limit(1)
            return s.execute(q).scalar() or ""

    def path(self, cid: uuid.UUID) -> list[str]:
        with self.factory() as s:
            ev = s.execute(select(CaseEvent).where(CaseEvent.case_id == cid).order_by(CaseEvent.id)).scalars().all()
            return [e.to_status for e in ev if e.from_status != e.to_status]  # type: ignore[misc]

    def approve(self, cid: uuid.UUID, decision: str = "approve", bundle_hash: str | None = None) -> None:
        with self.factory() as s, s.begin():
            b = latest_bundle(s, cid)
            assert b is not None
            s.add(Approval(case_id=cid, bundle_id=b.id, bundle_hash=bundle_hash or b.bundle_hash,
                           approver_sub="dr.lee", approver_role="clinician",
                           attestation_text="I reviewed the evidence.", decision=decision))

    def outbox(self, topic: str) -> list[dict[str, Any]]:
        with self.factory() as s:
            return [r.payload for r in s.execute(text("SELECT payload FROM outbox WHERE topic = :t AND done_at IS NULL"
                                                      " ORDER BY id"), {"t": topic})]


@pytest.fixture()
def harness(db: sessionmaker[Session]) -> Iterator[Harness]:
    with db() as s, s.begin():  # code validity is a network lookup in production; pre-seed the cache
        s.execute(text("INSERT INTO code_cache (system, code, valid) VALUES "
                       "(:h, 'E0424', true), ('http://hl7.org/fhir/sid/icd-10-cm', 'J44.9', true)"), {"h": HCPCS})
    settings = Settings(database_url=TEST_DB_URL, ehr_base_url="http://ehr.test/fhir", inquiry_interval_seconds=0)
    with db() as s, s.begin():
        load_policies(s)
    ehr, payer, cql = seed_ehr(), FakePayer(FIXTURES, crd_response()), FakeCql(CQL_RESULTS)
    llm = ScriptedLlm()
    gateway = fake_gateway(db, llm)
    gateway.guard = LlmGuard(db, default_policy())
    deps = Deps(factory=db, settings=settings, ehr=ehr, crd=payer, dtr=payer, cql=cql,  # type: ignore[arg-type]
                gateway=ToolGateway(ehr, default_policy(), db),  # type: ignore[arg-type]
                structural_validator=lambda b: {"available": True, "blocking": [], "advisory": []}, llm=gateway)
    runner = CaseRunner(deps, TEST_DB_URL)
    yield Harness(db, ehr, payer, cql, llm, gateway, settings, runner)
    runner.close()

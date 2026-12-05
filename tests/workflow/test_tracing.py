"""A whole case under tracing: the spans exist, and no patient identifier survives to the exporter."""
from __future__ import annotations

from tests.spans import EXPORTER, dump, exported
from tests.workflow.conftest import Harness, fact

PHI = ("Lee", "Ann", "000123", "1950-01-02", "Beth")
REST_SPO2 = fact("spo2_percent", "Resting SpO2 86% on room air", number=86, context="rest", oxygen="room_air",
                 when="[DATE-11d]")


def test_case_spans_carry_no_phi(harness: Harness) -> None:
    h = harness
    EXPORTER.clear()
    h.llm.responders["ExtractedFacts"] = lambda _u: {"facts": [REST_SPO2]}
    cid = h.new_case()
    assert h.runner.run(cid)["status"] == "AWAITING_APPROVAL"
    spans = exported()
    names = {s.name for s in spans}
    assert {"node.requirements", "node.gather_evidence", "node.critique", "llm.complete"} <= names
    llm = [s for s in spans if s.name == "llm.complete"]
    assert {s.attributes["llm.role"] for s in llm} >= {"quarantined_extractor", "policy_critic"}
    assert all(s.attributes["case.id"] == str(cid) for s in llm)
    text = dump(spans)
    assert not [x for x in PHI if x in text], [x for x in PHI if x in text]


def test_a_failing_node_exports_the_error_type_not_its_message(harness: Harness) -> None:
    h = harness
    EXPORTER.clear()
    order = h.ehr.read_ref("DeviceRequest/o1")
    order["requester"] = {"reference": "Practitioner/prac1"}  # assemble refuses: must be a PractitionerRole
    h.ehr.upsert(order)
    h.llm.responders["ExtractedFacts"] = lambda _u: {"facts": [REST_SPO2]}
    cid = h.new_case()
    assert h.runner.run(cid)["status"] == "ESCALATED"
    failed = [s for s in exported() if any(e.name == "exception" for e in s.events)]
    assert [s.name for s in failed] == ["node.assemble"]
    assert failed[0].attributes["error.type"] == "PermanentError"
    for s in failed:
        for e in s.events:
            if e.name == "exception":
                assert set(e.attributes or {}) <= {"exception.type", "exception.escaped"}
    assert not [x for x in PHI if x in dump(exported())]

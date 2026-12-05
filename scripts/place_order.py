"""Simulate a clinician signing a home-oxygen order in the EHR for a scenario patient."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from navigator.fhir.client import FhirAdminClient  # noqa: E402

HCPCS = "http://www.cms.gov/Medicare/Coding/HCPCSReleaseCodeSets"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("scenario")
    ap.add_argument("--ehr", default="http://localhost:8080/fhir")
    ap.add_argument("--code", default="E0424")
    ap.add_argument("--status", default="active")
    args = ap.parse_args()
    m = next(x for x in json.loads((ROOT / "data/scenarios.json").read_text()) if x["scenario"] == args.scenario)
    pid = m["patient_id"]
    order = {
        "resourceType": "DeviceRequest", "id": f"nav-order-{pid}-{args.code.lower()}", "status": args.status,
        "intent": "order", "priority": "routine",
        "codeCodeableConcept": {"coding": [{"system": HCPCS, "code": args.code,
                                            "display": "Stationary compressed gaseous oxygen system, rental"}]},
        "subject": {"reference": f"Patient/{pid}"},
        "requester": {"reference": "PractitionerRole/nav-prac-role-1"},
        "insurance": [{"reference": f"Coverage/{m['coverage_id']}"}],
        "reasonCode": [{"coding": [{"system": "http://hl7.org/fhir/sid/icd-10-cm", "code": "J44.9"}]}],
        "authoredOn": "2026-12-01T09:00:00Z",
    }
    res = FhirAdminClient(args.ehr).put(order)
    print(f"DeviceRequest/{res['id']} version {res['meta']['versionId']} ({args.scenario}, {args.code}, {args.status})")


if __name__ == "__main__":
    main()

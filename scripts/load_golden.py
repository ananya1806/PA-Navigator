"""Load the golden patients (evals/golden/cases.py) into the EHR. Idempotent (fixed ids, PUT).

Usage: uv run python scripts/load_golden.py [--ehr http://localhost:8080/fhir]
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT), str(ROOT / "scripts")]

from load_test_data import put_all, shared_resources  # noqa: E402

from evals.golden.cases import CASES, patient_resources  # noqa: E402
from navigator.fhir.client import FhirAdminClient  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ehr", default=os.environ.get("NAV_EHR_BASE_URL", "http://localhost:8080/fhir"))
    args = ap.parse_args()
    ehr = FhirAdminClient(args.ehr, timeout=120)
    put_all(ehr, shared_resources())
    for c in CASES:
        resources = patient_resources(c)
        put_all(ehr, resources)
        print(f"gold-{c.id}  {c.title:62s} {len(resources)} resources")


if __name__ == "__main__":
    main()

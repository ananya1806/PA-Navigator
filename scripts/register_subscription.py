"""Register (idempotently) the EHR subscription that pushes DeviceRequest changes to our webhook."""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from navigator.config import get_settings  # noqa: E402
from navigator.fhir.client import FhirAdminClient  # noqa: E402

SUB_ID = "pa-navigator-devicerequest"


def main() -> None:
    s = get_settings()
    ap = argparse.ArgumentParser()
    ap.add_argument("--ehr", default=s.ehr_base_url)
    ap.add_argument("--endpoint", default=f"{s.public_base_url.rstrip('/')}/webhooks/ehr")
    args = ap.parse_args()
    ehr = FhirAdminClient(args.ehr)
    sub = {
        "resourceType": "Subscription", "id": SUB_ID, "status": "requested",
        "reason": "PA Navigator: detect orders that may need prior authorization",
        # Evaluation orders (evals/golden) create their cases directly; they must not reach intake.
        "criteria": "DeviceRequest?status=active&_tag:not=urn:pa-navigator:eval|golden",
        "channel": {"type": "rest-hook", "endpoint": args.endpoint, "payload": "application/fhir+json",
                    "header": [f"X-Webhook-Secret: {s.webhook_secret}"]},
    }
    ehr.put(sub)
    for _ in range(30):
        status = ehr.read("Subscription", SUB_ID).get("status")
        if status == "active":
            print(f"Subscription/{SUB_ID} active -> {args.endpoint}")
            return
        time.sleep(1)
    raise SystemExit(f"Subscription/{SUB_ID} did not become active (status={status})")


if __name__ == "__main__":
    main()

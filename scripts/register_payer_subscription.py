"""Register (idempotently) our PAS Subscription at the payer: notify us when a pended request changes.

PAS uses the R4 Subscriptions Backport: the topic is PASSubscriptionTopic, filtered to our
organization's NPI. Notifications are only hints (navigator.tracker.handle_payer_notification runs
$inquire); the poller still catches anything the payer never sends.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from navigator.config import get_settings  # noqa: E402

SUB_ID = "pa-navigator-pas"
BACKPORT = "http://hl7.org/fhir/uv/subscriptions-backport/StructureDefinition/"


def main() -> None:
    s = get_settings()
    ap = argparse.ArgumentParser()
    ap.add_argument("--payer", default=s.payer_base_url)
    ap.add_argument("--endpoint", default=f"{s.public_base_url.rstrip('/')}/webhooks/payer")
    args = ap.parse_args()
    sub = {
        "resourceType": "Subscription", "id": SUB_ID, "status": "requested",
        "meta": {"profile": ["http://hl7.org/fhir/us/davinci-pas/StructureDefinition/profile-subscription"]},
        "reason": "PA Navigator: pended prior authorization decisions for our organization",
        "criteria": "http://hl7.org/fhir/us/davinci-pas/SubscriptionTopic/PASSubscriptionTopic",
        "_criteria": {"extension": [{"url": BACKPORT + "backport-filter-criteria",
                                     "valueString": f"orgIdentifier=http://hl7.org/fhir/sid/us-npi|{s.clinic_npi}"}]},
        "channel": {"type": "rest-hook", "endpoint": args.endpoint, "payload": "application/fhir+json",
                    "_payload": {"extension": [{"url": BACKPORT + "backport-payload-content",
                                                "valueCode": "full-resource"}]},
                    "header": [f"X-Webhook-Secret: {s.payer_webhook_secret.get_secret_value()}"]},
    }
    r = httpx.put(f"{args.payer.rstrip('/')}/fhir/Subscription/{SUB_ID}", json=sub, timeout=30,
                  headers={"Content-Type": "application/fhir+json"})
    if r.status_code >= 400:
        # Found in Phase 4: the reference payer (br-payer) stores the IG's example but its HAPI subscription
        # engine rejects topic-based criteria (HAPI-0013), so it never notifies. The $inquire poller
        # covers pended cases either way; this registration is for payers that do support it.
        raise SystemExit(f"payer refused the Subscription ({r.status_code}): {r.text[:600]}\n"
                         "Pended cases are still tracked by the $inquire poller.")
    got = httpx.get(f"{args.payer.rstrip('/')}/fhir/Subscription/{SUB_ID}", timeout=30).json()
    print(f"Subscription/{SUB_ID} at the payer: status {got.get('status')} -> {args.endpoint}")


if __name__ == "__main__":
    main()

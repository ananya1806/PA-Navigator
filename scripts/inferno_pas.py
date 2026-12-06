"""Send a real golden case's PAS request to an Inferno PAS client-suite session (conformance testing).

Inferno plays the payer. The case runs through the normal pipeline (CRD and DTR against the local
reference payer, the LLM roles, grounding, the bundle builder), is approved through the audited review
path, and the Commit Service submits it to Inferno's simulated PAS endpoint instead of the local payer.
The request and Inferno's response are saved under evals/inferno/ as evidence.

Usage:
  uv run python scripts/inferno_pas.py --inferno https://inferno.healthit.gov/suites/custom/<suite>/<session> \\
      --case 01 [--model rules] [--smart-client-id <id>]   # SMART sessions: --inferno .../custom/<suite>
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT), str(ROOT / "scripts")]

from eval_golden import EVAL_CLINICIAN, build  # noqa: E402
from sqlalchemy import select, text  # noqa: E402

from evals.golden.cases import CASES, order  # noqa: E402
from navigator.commit.service import handle_submit  # noqa: E402
from navigator.config import Settings  # noqa: E402
from navigator.db.models import Case, Submission  # noqa: E402
from navigator.errors import CaseBusy  # noqa: E402
from navigator.fhir.client import FhirAdminClient  # noqa: E402
from navigator.payer.http import PayerHttp  # noqa: E402
from navigator.payer.pas import PasClient  # noqa: E402
from navigator.payer.smart import SmartBackendAuth, load_key  # noqa: E402
from navigator.review import ATTESTATION, decide, required_acks  # noqa: E402
from navigator.workflow.runner import CaseRunner  # noqa: E402
from navigator.workflow.transitions import latest_bundle  # noqa: E402

OUT = ROOT / "evals" / "inferno"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--inferno", required=True, help="Inferno session base URL (without /fhir)")
    ap.add_argument("--case", default="01")
    ap.add_argument("--model", choices=["live", "rules"], default="rules")
    ap.add_argument("--smart-client-id", default=None,
                    help="authenticate with SMART Backend Services as this client (key: scripts/smart_keys.py)")
    args = ap.parse_args()

    settings = Settings()
    factory, deps, _local_pas, _llm = build(settings, args.model)
    runner = CaseRunner(deps, settings.database_url)
    c = next(x for x in CASES if x.id == args.case)
    o = FhirAdminClient(settings.ehr_base_url).put(order(c, f"inferno-{uuid.uuid4().hex[:6]}"))
    cid = uuid.uuid4()
    with factory() as s, s.begin():
        s.add(Case(id=cid, order_ref=f"DeviceRequest/{o['id']}", order_version=str(o["meta"]["versionId"]),
                   patient_ref=f"Patient/{c.patient_id}", coverage_ref=f"Coverage/gold-cov-{c.id}",
                   service_code=c.service, status="RECEIVED"))
    try:
        status = runner.run(cid, "inferno")["status"]
        print(f"case {str(cid)[:8]} (golden {c.id}): {status}")
        if status != "AWAITING_APPROVAL":
            raise SystemExit("the case did not reach approval; pick a case that drafts (e.g. 01)")
        with factory() as s, s.begin():
            b = latest_bundle(s, cid)
            assert b is not None
            decide(s, deps.gateway.policy, EVAL_CLINICIAN, cid, bundle_hash=b.bundle_hash, decision="approve",
                   attestation_text=ATTESTATION, comments=None, acks=sorted(required_acks(s, cid)))
        print("approved:", runner.run(cid, "approval")["status"])
        with factory() as s:
            payload = s.execute(text("SELECT payload FROM outbox WHERE topic = 'commit.submit' "
                                     "AND payload->>'case_id' = :c"), {"c": str(cid)}).scalar_one()
            bundle = latest_bundle(s, cid)
        auth = None
        if args.smart_client_id:  # the same client the Commit Service uses when NAV_PAYER_AUTH=smart
            key, kid = load_key(ROOT / "infra" / "payer-auth" / "smart-key.pem")
            auth = SmartBackendAuth(f"{args.inferno.rstrip('/')}/fhir", args.smart_client_id, key, kid,
                                    deps.settings.payer_smart_scope)
        inferno = PasClient(PayerHttp(args.inferno.rstrip("/"), 60, auth=auth), 60)
        t0 = time.time()
        # Inferno's simulated payer speaks standard X12 review actions (A3 = not certified), unlike br-payer:
        # a different payer, so its own profile (payer/pas.py REVIEW_ACTION_PROFILES).
        inferno_settings = deps.settings.model_copy(update={"payer_review_action_profile": "x12"})
        result = handle_submit(factory, inferno, inferno_settings, payload)
        print(f"Commit Service -> Inferno ({time.time() - t0:.1f}s): {result}")
        try:
            final = runner.run(cid, "submitted")["status"]
        except CaseBusy:  # a worker sharing this database (e.g. the demo's) is finishing the case
            for _ in range(30):
                time.sleep(1)
                with factory() as s:
                    final = s.get(Case, cid).status  # type: ignore[union-attr]
                if final not in ("SUBMITTING", "SUBMITTED"):
                    break
        with factory() as s:
            sub = s.execute(select(Submission).where(Submission.case_id == cid)
                            .order_by(Submission.created_at.desc()).limit(1)).scalar_one()
        print(f"final status: {final}; payer review action: {sub.review_action}; auth: {sub.auth_number}")
        OUT.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        assert bundle is not None
        (OUT / f"{stamp}-{c.id}-request.json").write_text(json.dumps(bundle.bundle_json, indent=1))
        (OUT / f"{stamp}-{c.id}-response.json").write_text(json.dumps(sub.response_json, indent=1))
        print(f"saved request and response under {OUT.relative_to(ROOT)}/")
    finally:
        runner.close()


if __name__ == "__main__":
    main()

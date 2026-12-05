"""Phase 2 exit check, end to end against the live stack (HAPI EHR + Da Vinci br-payer + CQL sidecar).

Exit criterion: a Group I patient goes RECEIVED -> ... -> SUBMITTED -> A1 with stub LLMs (since Phase 3:
the offline rule model, so this still runs without API keys), and a
worker-kill test resumes correctly. Concretely:

  1. Sign a real E0424 order in the EHR; the EHR's subscription creates the case.
  2. The worker is started with a chaos hook that hard-kills it (exit 137) as it enters the
     `prepopulate` node, after eligibility, CRD and the DTR package fetch have committed.
  3. A fresh worker picks the message up once the lease expires and resumes from the checkpoint:
     CRD and DTR are NOT called again, and the case reaches AWAITING_APPROVAL.
  4. A reviewer approves, binding the bundle hash. The Commit Service submits; the payer returns A1;
     the case closes as CLOSED_APPROVED with an authorization number.
  5. Invariants hold: a tampered approval hash is refused; the audit chain verifies.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from devauth import bearer  # noqa: E402  (scripts/ is on sys.path when run as a script)
from sqlalchemy import text  # noqa: E402

from navigator.audit.chain import seal, verify  # noqa: E402
from navigator.config import get_settings  # noqa: E402
from navigator.db.session import session_factory  # noqa: E402
from navigator.review import ATTESTATION  # noqa: E402

S = get_settings()
API = "http://localhost:8000"
PY = [sys.executable]
LOGS = ROOT / ".verify-logs"
MARKER = LOGS / "chaos-fired"


def run(*args: str) -> str:
    return subprocess.run(PY + list(args), cwd=ROOT, check=True, capture_output=True, text=True).stdout.strip()


def wait_for(pred, timeout: float = 60, what: str = "condition"):  # type: ignore[no-untyped-def]
    end = time.time() + timeout
    while time.time() < end:
        v = pred()
        if v:
            return v
        time.sleep(0.5)
    raise SystemExit(f"FAIL: timed out waiting for {what}")


def spawn(name: str, args: list[str], extra_env: dict[str, str] | None = None,
          cwd: Path = ROOT) -> subprocess.Popen[bytes]:
    # This check is about the workflow, not the models: the LLM roles use the offline rule model, so it
    # runs without API keys (the live models are Phase 3's exit check, scripts/eval_golden.py).
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src"), "NAV_OUTBOX_LEASE_SECONDS": "8",
           "NAV_LLM_ROUTES": '{"default": ["offline/rules-v1"]}', **(extra_env or {})}
    return subprocess.Popen(args, cwd=cwd, env=env, stdout=(LOGS / f"{name}.log").open("w"),  # noqa: SIM115
                            stderr=subprocess.STDOUT)


def up(url: str) -> bool:
    try:
        return httpx.get(url, timeout=1).status_code == 200
    except httpx.HTTPError:
        return False


def clear_scenario_orders(ehr_base_url: str) -> None:
    """Delete every scenario order: a check run leaves its order active, and the EHR would redeliver it
    into the next check's run (found when Phase 2's check followed Phase 4's)."""
    for x in json.loads((ROOT / "data/scenarios.json").read_text()):
        for code in ("e0424", "e0431"):
            httpx.delete(f"{ehr_base_url}/DeviceRequest/nav-order-{x['patient_id']}-{code}", timeout=10)


def main() -> None:
    LOGS.mkdir(exist_ok=True)
    MARKER.unlink(missing_ok=True)
    scen = next(x for x in json.loads((ROOT / "data/scenarios.json").read_text()) if x["scenario"] == "g1_rest")
    order_id = f"nav-order-{scen['patient_id']}-e0424"
    # Delete first: the EHR redelivers notifications that failed while our API was down, and a stale
    # one arriving after the reset would (correctly) be recorded as a revision. Keep the run clean.
    clear_scenario_orders(S.ehr_base_url)
    time.sleep(6)
    subprocess.run(PY + ["-m", "alembic", "downgrade", "base"], cwd=ROOT, check=True, capture_output=True)
    subprocess.run(PY + ["-m", "alembic", "upgrade", "head"], cwd=ROOT, check=True, capture_output=True)
    factory = session_factory()
    with factory() as s, s.begin():  # fresh checkpoints too (tables exist after the first run)
        s.execute(text("DO $$ BEGIN IF to_regclass('checkpoints') IS NOT NULL THEN "
                       "TRUNCATE checkpoints, checkpoint_blobs, checkpoint_writes; END IF; END $$"))

    procs: list[subprocess.Popen[bytes]] = []
    if not up("http://127.0.0.1:8090/healthz"):
        procs.append(spawn("cql", ["node", "server.js"], cwd=ROOT / "infra/cql-sidecar"))
    procs.append(spawn("api", PY + ["-m", "uvicorn", "navigator.api.app:app", "--host", "0.0.0.0", "--port", "8000"]))  # noqa: S104
    procs.append(spawn("commit", PY + ["-m", "navigator.commit"]))
    doomed = spawn("worker-chaos", PY + ["-m", "navigator.worker"],
                   {"NAV_CHAOS_KILL_AT": "prepopulate", "NAV_CHAOS_MARKER": str(MARKER)})
    try:
        wait_for(lambda: up(f"{API}/healthz") and up("http://127.0.0.1:8090/healthz"), what="API + CQL sidecar")
        print(run("scripts/register_subscription.py"))
        print(run("scripts/place_order.py", "g1_rest"))

        def case() -> dict[str, Any] | None:
            with factory() as s:
                row = s.execute(text("SELECT id, status FROM cases WHERE order_ref = :r"),
                                {"r": f"DeviceRequest/{order_id}"}).first()
            return {"id": str(row.id), "status": row.status} if row else None

        c = wait_for(case, 45, "the EHR subscription to create the case")
        print(f"1. case {c['id'][:8]} created from the EHR's subscription push")

        code = wait_for(lambda: doomed.poll(), 60, "the chaos hook to kill the worker")
        assert code == 137, f"worker exited {code}, expected 137 (killed)"

        def counts() -> dict[str, int]:
            with factory() as s:
                return {t: int(s.execute(text(f"SELECT count(*) FROM {t}")).scalar() or 0)  # noqa: S608
                        for t in ("crd_results", "dtr_packages", "answers")}
        before = counts()
        status = case()["status"]  # type: ignore[index]
        assert status == "DOCS_IN_PROGRESS" and before["crd_results"] == 1 and before["dtr_packages"] == 1 \
            and before["answers"] == 0, (status, before)
        print(f"2. worker killed (exit 137) entering `prepopulate`; case is {status}, CRD + DTR done, no answers yet")

        procs.append(spawn("worker", PY + ["-m", "navigator.worker"]))
        wait_for(lambda: case()["status"] in ("AWAITING_APPROVAL", "ESCALATED"), 90, "the resumed run")  # type: ignore[index]
        reviewer = bearer("dr.lee")  # a Keycloak login (make up-auth), since Phase 4
        detail = httpx.get(f"{API}/cases/{c['id']}", headers=reviewer).json()
        assert detail["status"] == "AWAITING_APPROVAL", json.dumps(detail["events"], indent=1)
        after = counts()
        assert after["crd_results"] == 1 and after["dtr_packages"] == 1, after
        resumed = "recovering from checkpoint at ('prepopulate',)" in (LOGS / "worker.log").read_text()
        assert resumed, "the new worker did not resume from the prepopulate checkpoint"
        print(f"3. new worker resumed from the `prepopulate` checkpoint; CRD/DTR not repeated; "
              f"{len(detail['answers'])} grounded answers; bundle v{detail['bundle']['version']} valid")
        for a in detail["answers"]:
            print(f"     {a['link_id']:<22} {a['method']:<4} {a['status']:<9} {json.dumps(a['value'])[:60]}")

        bad = {"bundle_hash": "0" * 64, "decision": "approve", "attestation_text": ATTESTATION,
               "acknowledged": sorted(detail["required_acks"])}
        r = httpx.post(f"{API}/cases/{c['id']}/approvals", json=bad, headers=reviewer)
        assert r.status_code == 409, r.text
        good = {**bad, "bundle_hash": detail["bundle"]["hash"]}
        r = httpx.post(f"{API}/cases/{c['id']}/approvals", json=good, headers=reviewer)
        assert r.status_code == 201, r.text
        print("4. approval with a stale bundle hash refused (409); approval bound to the real hash accepted")

        wait_for(lambda: case()["status"] in ("CLOSED_APPROVED", "ESCALATED", "PENDED", "DENIED"), 90,  # type: ignore[index]
                 "submission and decision")
        detail = httpx.get(f"{API}/cases/{c['id']}", headers=reviewer).json()
        moves = [e["to"] for e in detail["events"][1:] if e["to"] != e["from"]]
        path = " -> ".join([detail["events"][0]["to"], *moves])
        print(f"   path: {path}")
        assert detail["status"] == "CLOSED_APPROVED", json.dumps(detail["events"], indent=1)
        sub = detail["submissions"][-1]
        print(f"5. Commit Service submitted once (attempt {sub['attempt']}): payer said {sub['review_action']}, "
              f"auth {sub['auth_number']}, ClaimResponse/{sub['claim_response']}")

        seal(factory)
        with factory() as s:
            res = verify(s)
            actions = s.execute(text("SELECT action, count(*) FROM audit_log GROUP BY action ORDER BY 1")).all()
        assert res.ok and res.unsealed == 0, res
        print(f"6. audit chain verified: {res.rows_checked} rows sealed; " + ", ".join(f"{a}x{n}" for a, n in actions))
        print("\nPHASE 2 EXIT CRITERIA: PASS")
    finally:
        for p in [doomed, *procs]:
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    p.kill()


if __name__ == "__main__":
    main()

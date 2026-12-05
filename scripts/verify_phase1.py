"""Phase 1 exit check, end to end against the live stack (Postgres + HAPI EHR in docker compose).

Starts the API and worker, registers the EHR subscription, signs a real order in the EHR, then
hammers the webhook with duplicate deliveries. Passes only if:
  1. the EHR's own subscription delivery creates a case (real push, not simulated);
  2. 5 extra duplicate deliveries + an identical re-save still leave exactly ONE case;
  3. an ineligible (draft) order creates no case;
  4. the audit log verifies and is fully sealed.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from sqlalchemy import text  # noqa: E402

from navigator.audit.chain import seal, verify  # noqa: E402
from navigator.config import get_settings  # noqa: E402
from navigator.db.session import session_factory  # noqa: E402

S = get_settings()
API = "http://localhost:8000"
PY = [sys.executable]


def run(*args: str) -> str:
    return subprocess.run(PY + list(args), cwd=ROOT, check=True, capture_output=True, text=True).stdout.strip()


def wait_for(pred, timeout: float = 30, what: str = "condition"):  # type: ignore[no-untyped-def]
    end = time.time() + timeout
    while time.time() < end:
        v = pred()
        if v:
            return v
        time.sleep(0.5)
    raise SystemExit(f"FAIL: timed out waiting for {what}")


def main() -> None:
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    logs = ROOT / ".verify-logs"
    logs.mkdir(exist_ok=True)
    subprocess.run(PY + ["-m", "alembic", "downgrade", "base"], cwd=ROOT, check=True, capture_output=True)
    subprocess.run(PY + ["-m", "alembic", "upgrade", "head"], cwd=ROOT, check=True, capture_output=True)
    api = subprocess.Popen(PY + ["-m", "uvicorn", "navigator.api.app:app", "--host", "0.0.0.0", "--port", "8000"],  # noqa: S104
                           cwd=ROOT, env=env, stdout=(logs / "api.log").open("w"), stderr=subprocess.STDOUT)  # noqa: SIM115
    worker = subprocess.Popen(PY + ["-m", "navigator.worker"], cwd=ROOT, env=env,
                              stdout=(logs / "worker.log").open("w"), stderr=subprocess.STDOUT)  # noqa: SIM115
    factory = session_factory()
    try:
        wait_for(lambda: httpx.get(f"{API}/healthz").status_code == 200 if _up() else False, what="API")
        print(run("scripts/register_subscription.py"))

        scen = next(x for x in json.loads((ROOT / "data/scenarios.json").read_text()) if x["scenario"] == "g1_rest")
        order_id = f"nav-order-{scen['patient_id']}-e0424"
        # Start from a clean order state so the subscription fires on a fresh version.
        httpx.delete(f"{S.ehr_base_url}/DeviceRequest/{order_id}")
        print(run("scripts/place_order.py", "g1_rest"))

        def case_count() -> int:
            with factory() as s:
                return int(s.execute(text("SELECT count(*) FROM cases WHERE order_ref = :r"),
                                     {"r": f"DeviceRequest/{order_id}"}).scalar() or 0)

        wait_for(lambda: case_count() == 1, 45, "EHR subscription push to create the case")
        print("1. EHR subscription delivery created the case")

        order = httpx.get(f"{S.ehr_base_url}/DeviceRequest/{order_id}").json()
        h = {"X-Webhook-Secret": S.webhook_secret}
        statuses = [httpx.put(f"{API}/webhooks/ehr/DeviceRequest/{order_id}", json=order, headers=h).json()["status"]
                    for _ in range(5)]
        print(run("scripts/place_order.py", "g1_rest"))  # identical re-save
        time.sleep(4)
        assert case_count() == 1, f"expected 1 case, found {case_count()}"
        seen = ", ".join(sorted(set(statuses)))
        print(f"2. 5 duplicate deliveries ({seen}) + identical re-save -> still exactly 1 case")

        scenarios = json.loads((ROOT / "data/scenarios.json").read_text())
        draft = next(x for x in scenarios if x["scenario"] == "g1_exercise")
        print(run("scripts/place_order.py", "g1_exercise", "--status", "draft"))
        time.sleep(4)
        with factory() as s:
            n = s.execute(text("SELECT count(*) FROM cases WHERE patient_ref = :p"),
                          {"p": f"Patient/{draft['patient_id']}"}).scalar()
        assert n == 0, "draft order must not create a case"
        print("3. draft (unsigned) order created no case")

        seal(factory)
        with factory() as s:
            res = verify(s)
            events = s.execute(text("SELECT action FROM audit_log ORDER BY seq")).scalars().all()
        assert res.ok and res.unsealed == 0, res
        print(f"4. audit log verified: {res.rows_checked} rows, all sealed. Actions: {events}")
        print("\nPHASE 1 EXIT CRITERIA: PASS")
    finally:
        for p in (api, worker):
            p.terminate()
            p.wait(timeout=10)


def _up() -> bool:
    try:
        return httpx.get(f"{API}/healthz", timeout=1).status_code == 200
    except httpx.HTTPError:
        return False


if __name__ == "__main__":
    main()

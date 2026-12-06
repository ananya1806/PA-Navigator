"""Set up the demo inside Docker (`make demo-lite` runs this in the Navigator image). Idempotent.

1. Wait for Postgres, the EHR, the payer, the CQL sidecar and Keycloak.
2. Migrate the database; publish our payer module; load the policy text and the 40 synthetic golden
   patients; register the EHR -> Navigator subscription.
3. Sign six demo orders in the EHR, each showing one behaviour. The EHR's subscription pushes them to
   the Navigator, the worker drafts them, and they appear in the console queue.
"""
from __future__ import annotations

import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]

from sqlalchemy import Engine, create_engine, text  # noqa: E402

from evals.golden.cases import CASES, order  # noqa: E402
from navigator.config import get_settings  # noqa: E402
from navigator.fhir.client import FhirAdminClient  # noqa: E402

S = get_settings()
DEMO = {  # golden case -> what it shows
    "01": "Group I at rest: drafted from the chart, approve it and the payer certifies (A1)",
    "06": "Group II: edema only in the note; the AI-proposed answer needs your acknowledgement",
    "09": "Doesn't qualify (SpO2 94%): an honest draft; the payer would not certify",
    "12": "The note contradicts the chart: escalated to a person, side by side",
    "13": "Portable oxygen (E0431): no prior authorization needed, closed automatically",
    "14": "A prompt injection in the note: flagged, and its planted value rejected",
}


def wait(name: str, check, timeout: float = 600) -> None:  # type: ignore[no-untyped-def]
    t0 = time.time()
    while True:
        try:
            if check():
                print(f"  {name} ready ({time.time() - t0:.0f}s)", flush=True)
                return
        except Exception:  # noqa: S110 - still starting
            pass
        if time.time() - t0 > timeout:
            raise SystemExit(f"{name} did not come up within {timeout:.0f}s (docker compose logs {name})")
        time.sleep(3)


def up(url: str) -> bool:
    return httpx.get(url, timeout=5).status_code == 200


def run(*args: str) -> None:
    subprocess.run([sys.executable, *args], cwd=ROOT, check=True)


def confirm_delivery(engine: Engine, ehr: FhirAdminClient, orders: dict[str, dict[str, Any]]) -> None:
    """Each demo order must reach the Navigator's webhook. A subscription is a best-effort push: HAPI
    drops a notification that matches while it is rebuilding the delivery channel (Phase 6 findings).
    Re-signing a missed order with a new timestamp makes a new version and so a new notification;
    intake keeps one case per order, so this is safe to repeat."""
    for attempt in range(4):
        deadline = time.time() + 60
        while time.time() < deadline:
            with engine.connect() as c:  # received = queued by the webhook (the worker drafts it later)
                have = {r[0].split("/")[1] for r in c.execute(
                    text("SELECT dedupe_key FROM outbox WHERE dedupe_key LIKE 'ehr:DeviceRequest/%'"))}
            missing = [oid for oid in orders if oid not in have]
            if not missing:
                print("  all demo orders reached the Navigator", flush=True)
                return
            time.sleep(3)
        print(f"  not yet received: {', '.join(missing)}; signing again (try {attempt + 1})", flush=True)
        for oid in missing:  # a changed timestamp makes a new version; identical PUTs are no-ops in HAPI
            orders[oid]["authoredOn"] = datetime.now(UTC).isoformat(timespec="seconds")
            ehr.put(orders[oid])
    raise SystemExit("the EHR did not deliver the demo orders (docker compose logs ehr navigator-api)")


def main() -> None:
    print("waiting for the stack (the EHR and payer take a minute or two on first start)...", flush=True)
    engine = create_engine(S.database_url)
    wait("postgres", lambda: engine.connect().execute(text("SELECT 1")).scalar() == 1)
    wait("ehr", lambda: up(f"{S.ehr_base_url}/metadata"))
    wait("br-payer", lambda: up(f"{S.payer_base_url}/fhir/metadata"))
    # Answering /metadata isn't the same as ready: br-payer loads its built-in content after that, and
    # publishing our module meanwhile collides with it (HAPI 409). Wait until it holds any Library.
    wait("br-payer content", lambda: httpx.get(f"{S.payer_base_url}/fhir/Library?_count=1&_summary=count",
                                               timeout=10).json().get("total", 0) > 0)
    wait("cql-sidecar", lambda: up(f"{S.cql_sidecar_url}/healthz"))
    issuer = (S.oidc_internal_url or S.oidc_issuer).rstrip("/")
    wait("keycloak", lambda: up(f"{issuer}/.well-known/openid-configuration"))

    print("loading...", flush=True)
    run("-m", "alembic", "upgrade", "head")
    run("infra/payer/load_module.py", "--payer", S.payer_base_url)
    run("scripts/load_policies.py")
    run("scripts/load_golden.py", "--ehr", S.ehr_base_url)
    run("scripts/register_subscription.py")

    ehr = FhirAdminClient(S.ehr_base_url)
    orders = {f"demo-{c.id}": {**order(c, "demo"), "id": f"demo-{c.id}", "meta": {}}  # ordinary orders:
              for c in CASES if c.id in DEMO}                                        # the subscription sees them
    print("\ndemo orders signed in the EHR:")
    for oid, o in orders.items():
        try:
            ehr.read("DeviceRequest", oid)
            print(f"  {oid}  (already placed)  {DEMO[oid[5:]]}")
        except Exception:
            ehr.put(o)
            print(f"  {oid}  {DEMO[oid[5:]]}")
    confirm_delivery(engine, ehr, orders)
    print(f"\nOpen {S.console_base_url.rstrip('/')}/console and sign in as dr.lee (clinician). The cases appear")
    print("within a minute. Passwords for the synthetic users are in infra/keycloak/pa-navigator-realm.json.")


if __name__ == "__main__":
    main()

"""Chaos scenarios (plan §8.5), scripted against the live stack, with Toxiproxy between Navigator and
the payer (`make up-chaos`). Each scenario breaks one thing on purpose and checks the system both
recovers and does nothing twice.

  1. Payer down for 2 minutes -> circuit opens -> the case parks (no retry attempts spent, nothing
     dead-lettered) -> resumes by itself -> exactly one Claim at the payer.
  2. $submit times out AFTER the payer stored the claim -> $inquire adopts it -> one Claim, no resubmit.
  3. Payer notification dropped -> the poller finds the decision. br-payer never notifies and never pends
     what our criteria accept, so this runs in-process: tests/workflow/test_chaos_inprocess.py.
  4. Worker killed mid-case (at four different nodes, the critic included) -> a new worker resumes from
     the checkpoint -> the draft is identical to an uninterrupted run.
  5. Primary model rate-limited -> fallback model answers; every model rate-limited -> the case parks
     as llm_quota and resumes when quota returns. (A local stand-in serves the two "providers".)
  6. The EHR delivers the same notification 5 times (concurrently, then late) -> exactly one case.
  7. The chart changes after approval -> re-verification catches it -> back to review, nothing submitted.

The LLM roles use the offline rule model (except in 5), so this tests the system, not a model.
Results: evals/chaos/<timestamp>.json, read by the eval report for the "recovery" metric.

Usage: make up-chaos && uv run python scripts/chaos.py [--only 1,2]
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
from pydantic import SecretStr

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]

from sqlalchemy import func, select, text  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402

from evals.golden.cases import CASES, GoldenCase, order  # noqa: E402
from navigator.auth import User  # noqa: E402
from navigator.commit.service import handle_submit  # noqa: E402
from navigator.config import Settings  # noqa: E402
from navigator.cql_client import CqlClient  # noqa: E402
from navigator.db import outbox  # noqa: E402
from navigator.db.models import Answer, AuditEntry, Case, DeadLetter, LlmCall, OutboxMessage, Submission  # noqa: E402
from navigator.db.session import get_engine, session_factory  # noqa: E402
from navigator.docs.criteria import value_of  # noqa: E402
from navigator.errors import TransientError  # noqa: E402
from navigator.fhir.client import FhirAdminClient, FhirClient  # noqa: E402
from navigator.gateway.policy import default_policy  # noqa: E402
from navigator.gateway.tools import ToolGateway  # noqa: E402
from navigator.governance import LlmGuard  # noqa: E402
from navigator.intake.handler import TOPIC_CASE_CREATED, TOPIC_ORDER_CHANGED  # noqa: E402
from navigator.llm.factory import build_gateway  # noqa: E402
from navigator.llm.offline import critique, extract, map_answers  # noqa: E402
from navigator.payer.crd import CrdClient  # noqa: E402
from navigator.payer.dtr import DtrClient  # noqa: E402
from navigator.payer.pas import PasClient  # noqa: E402
from navigator.review import ATTESTATION, decide, required_acks  # noqa: E402
from navigator.worker import COMMIT_TOPICS, Worker, build_handlers, payer_http  # noqa: E402
from navigator.workflow.nodes import TOPIC_COMMIT_SUBMIT, Deps  # noqa: E402
from navigator.workflow.runner import CaseRunner  # noqa: E402
from navigator.workflow.transitions import latest_bundle  # noqa: E402

TOXI = "http://127.0.0.1:8474"
PROXIED_PAYER = "http://localhost:18081"
LLM_STUB_PORT = 18090
OUT = ROOT / "evals" / "chaos"
LOGS = ROOT / ".verify-logs"
CLINICIAN = User(sub="chaos-clinician", username="chaos.clinician", roles=("clinician",))
GOLD = {c.id: c for c in CASES}
RUN = uuid.uuid4().hex[:6]


# ----------------------------------------------------------------------------------------- plumbing

class Toxi:
    def __init__(self) -> None:
        self.http = httpx.Client(base_url=TOXI, timeout=10)

    def setup(self) -> None:
        self.http.delete("/proxies/payer")
        r = self.http.post("/proxies", json={"name": "payer", "listen": "0.0.0.0:18081",
                                             "upstream": "br-payer:8081", "enabled": True})
        r.raise_for_status()

    def enabled(self, on: bool) -> None:
        self.http.post("/proxies/payer", json={"enabled": on}).raise_for_status()

    def hold_responses(self) -> None:
        """Requests reach the payer; its responses never come back (the client times out)."""
        self.http.post("/proxies/payer/toxics", json={"name": "hold", "type": "timeout", "stream": "downstream",
                                                      "attributes": {"timeout": 0}}).raise_for_status()

    def release(self) -> None:
        self.http.delete("/proxies/payer/toxics/hold")


def settings(**over: Any) -> Settings:
    base: dict[str, Any] = {"payer_base_url": PROXIED_PAYER, "llm_routes": {"default": ["offline/rules-v1"]},
                            "payer_submit_timeout_seconds": 8.0, "payer_circuit_cooldown_seconds": 15.0,
                            "inquiry_interval_seconds": 5.0, "llm_mode": "live"}
    return Settings().model_copy(update={**base, **over})


def deps_for(s: Settings, factory: sessionmaker[Session]) -> tuple[Deps, PasClient]:
    ehr = FhirClient(s.ehr_base_url)
    payer = payer_http(s)  # a fresh circuit breaker per scenario
    policy = default_policy()
    d = Deps(factory=factory, settings=s, ehr=ehr, crd=CrdClient(payer), dtr=DtrClient(payer),
             cql=CqlClient(s.cql_sidecar_url), gateway=ToolGateway(ehr, policy, factory),
             llm=build_gateway(s, factory, guard=LlmGuard(factory, policy)))
    return d, PasClient(payer, s.payer_submit_timeout_seconds)


def new_case(c: GoldenCase, factory: sessionmaker[Session], s: Settings, tag: str) -> uuid.UUID:
    o = FhirAdminClient(s.ehr_base_url).put(order(c, f"x{RUN}-{tag}".replace("_", "-")[:40]))
    cid = uuid.uuid4()
    with factory() as db, db.begin():
        db.add(Case(id=cid, order_ref=f"DeviceRequest/{o['id']}", order_version=str(o["meta"]["versionId"]),
                    patient_ref=f"Patient/{c.patient_id}", coverage_ref=f"Coverage/gold-cov-{c.id}",
                    service_code=c.service, status="RECEIVED"))
    return cid


def status(factory: sessionmaker[Session], cid: uuid.UUID) -> tuple[str, str | None]:
    with factory() as db:
        c = db.get(Case, cid)
        assert c is not None
        return c.status, c.sub_status


def approve(factory: sessionmaker[Session], cid: uuid.UUID) -> None:
    with factory() as db, db.begin():
        b = latest_bundle(db, cid)
        assert b is not None
        decide(db, default_policy(), CLINICIAN, cid, bundle_hash=b.bundle_hash, decision="approve",
               attestation_text=ATTESTATION, comments=None, acks=sorted(required_acks(db, cid)))


def commit_payload(factory: sessionmaker[Session], cid: uuid.UUID) -> dict[str, Any]:
    with factory() as db:
        q = text("SELECT payload FROM outbox WHERE topic = :t AND payload->>'case_id' = :c ORDER BY id DESC LIMIT 1")
        return dict(db.execute(q, {"t": TOPIC_COMMIT_SUBMIT, "c": str(cid)}).scalar_one())


def claims_at_payer(factory: sessionmaker[Session], cid: uuid.UUID) -> int:
    """Claims the payer holds with our idempotency key (asked directly, not through the proxy)."""
    with factory() as db:
        keys = list(db.execute(select(Submission.idempotency_key).where(Submission.case_id == cid)).scalars())
    total = 0
    for key in set(keys):
        r = httpx.get(f"{Settings().payer_base_url}/fhir/Claim", params={"identifier": key, "_summary": "count"},
                      timeout=20)
        total += int(r.json().get("total", 0))
    return total


def drive(worker: Worker, until: Callable[[], bool], timeout: float, what: str) -> None:
    end = time.time() + timeout
    while time.time() < end:
        if until():
            return
        if worker.run_once(batch=1) == 0:
            time.sleep(1)
    raise AssertionError(f"timed out after {timeout:.0f}s waiting for {what}")


def answers(factory: sessionmaker[Session], cid: uuid.UUID) -> dict[str, Any]:
    with factory() as db:
        return {a.link_id: [value_of(a.answer), a.method, a.status]
                for a in db.execute(select(Answer).where(Answer.case_id == cid)).scalars()}


# ---------------------------------------------------------------------------------------- scenarios

def s1_payer_down(factory: sessionmaker[Session], toxi: Toxi) -> dict[str, Any]:
    s = settings()
    handlers = build_handlers(s, FhirClient(s.ehr_base_url), factory)
    _, pas = deps_for(s, factory)
    handlers[TOPIC_COMMIT_SUBMIT] = lambda db, p: handle_submit(factory, pas, s, p)
    worker = Worker(factory, handlers, s, f"chaos-s1-{RUN}")
    cid = new_case(GOLD["01"], factory, s, "s1")
    toxi.enabled(False)
    t0 = time.time()
    with factory() as db, db.begin():
        outbox.enqueue(db, TOPIC_CASE_CREATED, {"case_id": str(cid)})
    end = t0 + 120
    while time.time() < end:  # two minutes of a dead payer
        if worker.run_once(batch=1) == 0:
            time.sleep(1)
    st, sub = status(factory, cid)
    with factory() as db:
        attempts = db.execute(select(func.max(OutboxMessage.attempts)).where(
            OutboxMessage.payload["case_id"].astext == str(cid))).scalar()
        dead = db.execute(select(func.count()).select_from(DeadLetter).where(
            DeadLetter.payload["case_id"].astext == str(cid))).scalar()
    during = {"status": st, "sub_status": sub, "max_attempts_spent": attempts, "dead_lettered": dead}
    toxi.enabled(True)
    drive(worker, lambda: status(factory, cid)[0] == "AWAITING_APPROVAL", 150, "the case to resume")
    resumed_after = round(time.time() - t0 - 120, 1)
    approve(factory, cid)
    drive(worker, lambda: status(factory, cid)[0] in ("CLOSED_APPROVED", "ESCALATED", "DENIED"), 120, "decision")
    n_claims = claims_at_payer(factory, cid)
    ok = (sub == "payer_unavailable" and (attempts or 0) <= 1 and dead == 0
          and status(factory, cid)[0] == "CLOSED_APPROVED" and n_claims == 1)
    return {"passed": ok, "during_outage": during, "resumed_seconds_after_recovery": resumed_after,
            "final": status(factory, cid)[0], "claims_at_payer": n_claims}


def s2_lost_submit_response(factory: sessionmaker[Session], toxi: Toxi) -> dict[str, Any]:
    s = settings()
    d, pas = deps_for(s, factory)
    runner = CaseRunner(d, s.database_url)
    try:
        cid = new_case(GOLD["02"], factory, s, "s2")
        assert runner.run(cid)["status"] == "AWAITING_APPROVAL"
        approve(factory, cid)
        assert runner.run(cid, "approval")["status"] == "SUBMITTING"
        payload = commit_payload(factory, cid)
        toxi.hold_responses()
        try:
            first = handle_submit(factory, pas, s, payload)
        except TransientError as e:
            first = f"timed out: {str(e)[:80]}"
        finally:
            toxi.release()
        time.sleep(2)
        second = handle_submit(factory, pas, s, payload)
        final = runner.run(cid, "submitted")["status"]
        with factory() as db:
            subs = db.execute(select(Submission).where(Submission.case_id == cid)).scalars().all()
        n_claims = claims_at_payer(factory, cid)
        ok = first.startswith("timed out") and second.startswith("adopted") and len(subs) == 1 and n_claims == 1 \
            and final == "CLOSED_APPROVED"
        return {"passed": ok, "first_attempt": first, "second_attempt": second, "submission_rows": len(subs),
                "claims_at_payer": n_claims, "final": final}
    finally:
        runner.close()


def s4_worker_kills(factory: sessionmaker[Session], toxi: Toxi) -> dict[str, Any]:
    s = settings()
    d, _ = deps_for(s, factory)
    runner = CaseRunner(d, s.database_url)
    try:
        base = new_case(GOLD["06"], factory, s, "s4-base")
        assert runner.run(base)["status"] == "AWAITING_APPROVAL"
    finally:
        runner.close()
    want = answers(factory, base)
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src"), "NAV_PAYER_BASE_URL": PROXIED_PAYER,
           "NAV_LLM_ROUTES": json.dumps(s.llm_routes), "NAV_OUTBOX_LEASE_SECONDS": "5"}
    runs = []
    for node in ("gather_evidence", "map_answers", "critique", "assemble"):
        cid = new_case(GOLD["06"], factory, s, f"s4-{node}")
        marker = LOGS / f"chaos-{RUN}-{node}"
        with factory() as db, db.begin():
            outbox.enqueue(db, TOPIC_CASE_CREATED, {"case_id": str(cid)})
        log1 = (LOGS / f"chaos-worker-{node}.log").open("w")
        doomed = subprocess.Popen([sys.executable, "-m", "navigator.worker"], cwd=ROOT, stdout=log1,
                                  stderr=subprocess.STDOUT,
                                  env={**env, "NAV_CHAOS_KILL_AT": node, "NAV_CHAOS_MARKER": str(marker)})
        code = doomed.wait(timeout=120)
        log2 = (LOGS / f"chaos-worker-{node}-resume.log").open("w")
        fresh = subprocess.Popen([sys.executable, "-m", "navigator.worker"], cwd=ROOT, stdout=log2,
                                 stderr=subprocess.STDOUT, env=env)
        try:
            end = time.time() + 120
            while time.time() < end and status(factory, cid)[0] not in ("AWAITING_APPROVAL", "ESCALATED"):
                time.sleep(1)
        finally:
            fresh.terminate()
            fresh.wait(timeout=15)
        got = answers(factory, cid)
        resumed = f"recovering from checkpoint at ('{node}',)" in (LOGS / f"chaos-worker-{node}-resume.log").read_text()
        runs.append({"killed_at": node, "exit_code": code, "resumed_from_checkpoint": resumed,
                     "final": status(factory, cid)[0], "same_draft": got == want})
    passed = sum(1 for r in runs if r["exit_code"] == 137 and r["final"] == "AWAITING_APPROVAL" and r["same_draft"])
    return {"passed": passed == len(runs), "kills": runs, "recovery": {"passed": passed, "total": len(runs)}}


class LlmStub(BaseHTTPRequestHandler):
    """Two OpenAI-compatible "providers" (/primary, /fallback) that rate-limit on cue. When up, they
    answer with the offline rule model, so the content is deterministic."""

    modes: dict[str, str] = {"primary": "ok", "fallback": "ok"}

    def do_POST(self) -> None:  # noqa: N802
        provider = self.path.strip("/").split("/")[0]
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.modes.get(provider) != "ok":
            self._send(429, {"error": {"message": "quota exceeded (chaos)"}})
            return
        user = next(m["content"] for m in body["messages"] if m["role"] == "user")
        fn = critique if '"policy"' in user else map_answers if '"items"' in user else extract
        self._send(200, {"choices": [{"message": {"content": json.dumps(fn(user))}}],
                         "usage": {"prompt_tokens": len(user) // 4, "completion_tokens": 50}, "model": body["model"]})

    def _send(self, code: int, data: dict[str, Any]) -> None:
        raw = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *_: Any) -> None:
        pass


def s5_llm_quota(factory: sessionmaker[Session], toxi: Toxi) -> dict[str, Any]:
    server = ThreadingHTTPServer(("127.0.0.1", LLM_STUB_PORT), LlmStub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{LLM_STUB_PORT}"
    # Route names carry the run id: recorded answers from an earlier chaos run must not replay here.
    s = settings(llm_routes={"default": [f"gemini/chaos-primary-{RUN}", f"groq/chaos-fallback-{RUN}"]},
                 gemini_base_url=f"{base}/primary", groq_base_url=f"{base}/fallback",
                 gemini_api_key=SecretStr("chaos-test"), groq_api_key=SecretStr("chaos-test"))
    try:
        # A: the primary is rate-limited, the fallback answers
        LlmStub.modes = {"primary": "429", "fallback": "ok"}
        d, _ = deps_for(s, factory)
        runner = CaseRunner(d, s.database_url)
        try:
            a = new_case(GOLD["03"], factory, s, "s5a")
            a_status = runner.run(a)["status"]
        finally:
            runner.close()
        with factory() as db:
            by_route = dict(db.execute(select(LlmCall.model_alias, func.count()).where(LlmCall.case_id == a)
                                       .group_by(LlmCall.model_alias)).all())
        # B: both rate-limited -> parks as llm_quota; quota returns -> resumes by itself
        LlmStub.modes = {"primary": "429", "fallback": "429"}
        handlers = build_handlers(s, FhirClient(s.ehr_base_url), factory)
        worker = Worker(factory, handlers, s, f"chaos-s5-{RUN}", exclude=COMMIT_TOPICS)
        b = new_case(GOLD["04"], factory, s, "s5b")
        with factory() as db, db.begin():
            outbox.enqueue(db, TOPIC_CASE_CREATED, {"case_id": str(b)})
        drive(worker, lambda: status(factory, b)[1] == "llm_quota", 60, "the case to park")
        with factory() as db:
            spent = db.execute(select(func.max(OutboxMessage.attempts)).where(
                OutboxMessage.payload["case_id"].astext == str(b))).scalar()
        LlmStub.modes = {"primary": "ok", "fallback": "ok"}
        t0 = time.time()
        drive(worker, lambda: status(factory, b)[0] == "AWAITING_APPROVAL", 150, "the parked case to resume")
        ok = (a_status == "AWAITING_APPROVAL" and by_route.get(f"groq/chaos-fallback-{RUN}", 0) > 0
              and by_route.get(f"gemini/chaos-primary-{RUN}", 0) > 0 and (spent or 0) == 0)
        return {"passed": ok, "fallback": {"status": a_status, "calls_by_route": by_route},
                "both_limited": {"parked_as": "llm_quota", "attempts_spent": spent,
                                 "resumed_seconds_after_quota_returned": round(time.time() - t0, 1)}}
    finally:
        server.shutdown()


def s6_duplicate_notifications(factory: sessionmaker[Session], toxi: Toxi) -> dict[str, Any]:
    from fastapi.testclient import TestClient

    from navigator.api.app import create_app

    s = settings()
    o = FhirAdminClient(s.ehr_base_url).put({**order(GOLD["09"], f"chaos-{RUN}-s6"),
                                             "meta": {}})  # an ordinary order this time
    api = TestClient(create_app(factory, s))
    url = f"/webhooks/ehr/DeviceRequest/{o['id']}"
    body = {"resourceType": "DeviceRequest", "id": o["id"], "meta": {"versionId": o["meta"]["versionId"]}}
    hdr = {"X-Webhook-Secret": s.webhook_secret}
    results: list[str] = []
    threads = [threading.Thread(target=lambda: results.append(api.put(url, json=body, headers=hdr).json()["status"]))
               for _ in range(5)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    worker = Worker(factory, build_handlers(s, FhirClient(s.ehr_base_url), factory), s, f"chaos-s6-{RUN}",
                    topics=[TOPIC_ORDER_CHANGED])
    while worker.run_once() > 0:
        pass
    late = [api.put(url, json=body, headers=hdr).json()["status"] for _ in range(5)]  # late redeliveries
    while worker.run_once() > 0:
        pass
    with factory() as db:
        n = db.execute(select(func.count()).select_from(Case)
                       .where(Case.order_ref == f"DeviceRequest/{o['id']}")).scalar()
    ok = n == 1 and sorted(results).count("queued") == 1 and set(late) == {"duplicate"}
    return {"passed": ok, "concurrent": sorted(results), "late": late, "cases": n}


def s7_chart_changes_after_approval(factory: sessionmaker[Session], toxi: Toxi) -> dict[str, Any]:
    s = settings()
    d, _ = deps_for(s, factory)
    runner = CaseRunner(d, s.database_url)
    admin = FhirAdminClient(s.ehr_base_url)
    c = GOLD["01"]
    obs_id = f"gold-chaos-{RUN}"
    try:
        cid = new_case(c, factory, s, "s7")
        assert runner.run(cid)["status"] == "AWAITING_APPROVAL"
        approve(factory, cid)
        admin.put({"resourceType": "Observation", "id": obs_id, "status": "final",
                   "code": {"coding": [{"system": "http://loinc.org", "code": "59408-5"}]},
                   "subject": {"reference": f"Patient/{c.patient_id}"}, "effectiveDateTime": "2026-12-01T08:00:00Z",
                   "valueQuantity": {"value": 95, "unit": "%"}})
        after = runner.run(cid, "approval")["status"]
        with factory() as db:
            drift = db.execute(select(AuditEntry.details).where(AuditEntry.case_id == cid,
                                                                AuditEntry.action == "evidence.drift")).scalar()
            queued = db.execute(text("SELECT count(*) FROM outbox WHERE topic = :t AND payload->>'case_id' = :c"),
                                {"t": TOPIC_COMMIT_SUBMIT, "c": str(cid)}).scalar()
        ok = after == "AWAITING_APPROVAL" and drift is not None and queued == 0
        return {"passed": ok, "after_approval": after, "submissions_queued": queued,
                "drift": (drift or {}).get("changes")}
    finally:
        runner.close()
        httpx.delete(f"{s.ehr_base_url}/Observation/{obs_id}")  # golden patients are shared: put it back


SCENARIOS: dict[str, tuple[str, Callable[[sessionmaker[Session], Toxi], dict[str, Any]]]] = {
    "1": ("payer down for 2 minutes", s1_payer_down),
    "2": ("$submit response lost after the payer stored it", s2_lost_submit_response),
    "4": ("worker killed mid-case, at four nodes", s4_worker_kills),
    "5": ("model rate limits: fallback, then all routes", s5_llm_quota),
    "6": ("duplicate EHR notifications", s6_duplicate_notifications),
    "7": ("chart changes after approval", s7_chart_changes_after_approval),
}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="")
    args = ap.parse_args()
    only = {x.strip() for x in args.only.split(",") if x.strip()}
    LOGS.mkdir(exist_ok=True)
    OUT.mkdir(parents=True, exist_ok=True)
    toxi = Toxi()
    toxi.setup()
    factory = session_factory(get_engine(Settings().database_url))
    results: dict[str, Any] = {"run": RUN, "started": time.strftime("%Y-%m-%d %H:%M:%S"), "scenarios": {}}
    for key, (name, fn) in SCENARIOS.items():
        if only and key not in only:
            continue
        t0 = time.time()
        print(f"scenario {key}: {name} ...", flush=True)
        try:
            r = fn(factory, toxi)
        except Exception as e:  # a crash is a failed scenario, reported, not a failed run
            r = {"passed": False, "error": f"{type(e).__name__}: {e}"[:600]}
        finally:
            toxi.release()
            toxi.enabled(True)
        r["seconds"] = round(time.time() - t0, 1)
        results["scenarios"][key] = {"name": name, **r}
        print(f"  {'PASS' if r['passed'] else 'FAIL'} ({r['seconds']}s) "
              + json.dumps({k: v for k, v in r.items() if k not in ('passed', 'seconds')}, default=str)[:700],
              flush=True)
    results["scenarios"]["3"] = {"name": "payer notification dropped", "passed": None,
                                 "note": "in-process: tests/workflow/test_chaos_inprocess.py "
                                         "(br-payer never notifies, and never pends what our criteria accept)"}
    if "4" in results["scenarios"] and "recovery" in results["scenarios"]["4"]:
        results["recovery"] = results["scenarios"]["4"]["recovery"]
    ran = [v for v in results["scenarios"].values() if v["passed"] is not None]
    results["passed"] = all(v["passed"] for v in ran)
    path = OUT / f"{time.strftime('%Y%m%d-%H%M%S')}-{RUN}.json"
    path.write_text(json.dumps(results, indent=1, default=str))
    print(f"\n{sum(1 for v in ran if v['passed'])}/{len(ran)} scenarios passed -> {path.relative_to(ROOT)}")
    sys.exit(0 if results["passed"] else 1)


if __name__ == "__main__":
    main()

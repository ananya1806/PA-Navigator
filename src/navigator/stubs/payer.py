"""Payer stub: replays recorded br-payer fixtures and injects faults on demand.

Two jobs: (1) dev-lite runs without the 1.3 GB Java payer; (2) chaos tests need a payer we can make
misbehave on cue (5xx, timeouts, "stored the claim but the response was lost").

Run: uv run uvicorn navigator.stubs.payer:app --port 8091
"""
from __future__ import annotations

import asyncio
import copy
import json
import uuid
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

FIXTURES = Path(__file__).resolve().parents[3] / "tests" / "fixtures" / "payer" / "home-oxygen-therapy"


def _load(name: str) -> Any:
    return json.loads((FIXTURES / f"{name}.json").read_text())


class FaultPlan(BaseModel):
    # none | error_503 | timeout | drop_response_after_store
    mode: str = "none"
    remaining: int = 0  # how many requests the fault applies to (0 = none)
    delay_seconds: float = 30.0


class StubState:
    def __init__(self) -> None:
        self.fault = FaultPlan()
        self.claims: list[dict[str, Any]] = []  # what the "payer" has stored, for idempotency tests


def create_app() -> FastAPI:
    app = FastAPI(title="payer-stub")
    state = StubState()
    app.state.stub = state

    async def maybe_fault(store: dict[str, Any] | None = None) -> JSONResponse | None:
        f = state.fault
        if f.remaining <= 0 or f.mode == "none":
            return None
        f.remaining -= 1
        if f.mode == "error_503":
            return JSONResponse({"resourceType": "OperationOutcome"}, status_code=503)
        if f.mode == "timeout":
            await asyncio.sleep(f.delay_seconds)
            return None
        if f.mode == "drop_response_after_store" and store is not None:
            state.claims.append(store)
            await asyncio.sleep(f.delay_seconds)  # client times out; the claim IS stored
        return None

    @app.post("/_stub/faults")
    def set_faults(plan: FaultPlan) -> dict[str, Any]:
        state.fault = plan
        return plan.model_dump()

    @app.get("/_stub/claims")
    def stored_claims() -> list[dict[str, Any]]:
        return state.claims

    @app.post("/_stub/reset")
    def reset() -> dict[str, str]:
        state.fault = FaultPlan()
        state.claims.clear()
        return {"status": "reset"}

    @app.get("/cds-services")
    async def discovery() -> Any:
        return _load("../cds-services") if (FIXTURES.parent / "cds-services.json").exists() else {"services": []}

    @app.post("/cds-services/order-sign-crd")
    async def order_sign(request: Request) -> Any:
        if (r := await maybe_fault()) is not None:
            return r
        await request.json()
        return _load("crd-order-sign.response")

    @app.post("/fhir/Questionnaire/$questionnaire-package")
    async def questionnaire_package() -> Any:
        if (r := await maybe_fault()) is not None:
            return r
        return _load("dtr-canonical.response")

    @app.post("/fhir/Claim/$submit")
    async def submit(request: Request) -> Any:
        bundle = await request.json()
        claim = next(e["resource"] for e in bundle.get("entry", []) if e["resource"]["resourceType"] == "Claim")
        record = {"identifier": claim.get("identifier"), "id": str(uuid.uuid4())}
        if (r := await maybe_fault(store=record)) is not None:
            return r
        if record not in state.claims:
            state.claims.append(record)
        resp = copy.deepcopy(_load("pas-initial.response"))
        resp["id"] = record["id"]
        return resp

    @app.post("/fhir/Claim/$inquire")
    async def inquire(request: Request) -> Any:
        if (r := await maybe_fault()) is not None:
            return r
        await request.json()
        return _load("pas-inquiry.response")

    return app


app = create_app()

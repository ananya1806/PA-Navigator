"""The provider's Python criteria (docs/criteria.py) and the payer module's CQL
(HomeOxygenMedicareCriteria) must agree on every case in tests/unit/test_criteria.py.

The CQL runs in the CQL sidecar from the ELM that infra/payer/load_module.py compiled. Skipped when
the sidecar isn't running or the module hasn't been compiled.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from navigator.cql_client import CqlClient
from navigator.docs.criteria import evaluate
from tests.unit.test_criteria import CASES, ORDER

ELM = Path(__file__).resolve().parents[2] / ".cache/elm/HomeOxygenMedicare/HomeOxygenMedicareCriteria.json"
SIDECAR = "http://127.0.0.1:8090"
EXPECT = {"qualifies": "approve", "does_not_qualify": "deny", "incomplete": "pend"}


@pytest.fixture(scope="module")
def cql() -> CqlClient:
    if not ELM.exists():
        pytest.skip("payer module not compiled (run: make load-module)")
    try:
        httpx.get(f"{SIDECAR}/healthz", timeout=2).raise_for_status()
    except httpx.HTTPError:
        pytest.skip("CQL sidecar not running (docker compose up -d cql-sidecar)")
    return CqlClient(SIDECAR)


def bundle(answers: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    qr = {"resourceType": "QuestionnaireResponse", "id": "qr1", "status": "completed",
          "questionnaire": "http://pa-navigator.example/fhir/Questionnaire/home-o2-medicare|1.0.1",
          "subject": {"reference": "Patient/p1"},
          "item": [{"linkId": k, "answer": v} for k, v in answers.items()]}
    return {"resourceType": "Bundle", "type": "collection",
            "entry": [{"resource": {"resourceType": "Patient", "id": "p1"}}, {"resource": qr}]}


@pytest.mark.parametrize(("name", "answers", "verdict"), CASES, ids=[c[0] for c in CASES])
def test_python_and_payer_cql_agree(cql: CqlClient, name: str, answers: dict[str, Any], verdict: str) -> None:
    elm = json.loads(ELM.read_text())
    out = cql.evaluate([elm], elm["library"]["identifier"]["id"], bundle(answers))
    assert evaluate(answers, ORDER, 60).verdict == verdict
    assert out["Decision"] == EXPECT[verdict], f"{name}: CQL says {out['Decision']}, Python says {verdict}"

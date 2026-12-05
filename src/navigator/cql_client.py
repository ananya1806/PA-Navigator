"""Client for the CQL sidecar (infra/cql-sidecar): evaluates payer-supplied ELM against a patient
bundle we fetched read-only. The sidecar has no credentials and no route to anything but us."""
from __future__ import annotations

from typing import Any

from navigator.payer.http import CircuitBreaker, PayerHttp


class CqlClient:
    def __init__(self, base_url: str, timeout: float = 15.0) -> None:
        self.http = PayerHttp(base_url, timeout, max_attempts=2, breaker=CircuitBreaker("cql"))

    def evaluate(self, libraries: list[dict[str, Any]], main: str, patient_bundle: dict[str, Any],
                 parameters: dict[str, Any] | None = None) -> dict[str, Any]:
        body = {"libraries": libraries, "main": main, "patientBundle": patient_bundle,
                "parameters": parameters or {}}
        out = self.http.post_json("/evaluate", body, content_type="application/json")
        results = out.get("results")
        return results if isinstance(results, dict) else {}

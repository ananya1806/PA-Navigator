"""HTTP plumbing shared by the payer clients (and the CQL sidecar client).

Reads (CRD, DTR, $inquire) are safe to retry. `$submit` is NOT: a timeout there means "outcome
unknown", which the Commit Service resolves with $inquire before it ever sends again (§5.3). So
callers choose `retry=False` for submit and get the raw TransientError back.

A circuit breaker sits in front of every call (Phase 5, chaos scenario 1). After `threshold`
consecutive transient failures (timeouts, connection errors, 429, 5xx) it opens for `cooldown`
seconds: calls fail at once with `Unavailable`, and the worker parks the case instead of hammering a
dependency that is down and burning the case's retry attempts. After the cooldown one trial call
goes through (half-open); a success closes the circuit, a failure opens it again.
"""
from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Any

import httpx
from tenacity import RetryCallState, retry, stop_after_attempt

from navigator.errors import PermanentError, TransientError, Unavailable
from navigator.fhir.client import FHIR_JSON, _wait, raise_for_fhir
from navigator.telemetry import set_attrs, span


class CircuitBreaker:
    def __init__(self, name: str = "payer", threshold: int = 3, cooldown: float = 30.0,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.name, self.threshold, self.cooldown, self.clock = name, threshold, cooldown, clock
        self.failures = 0
        self.opened_at: float | None = None
        self._lock = threading.Lock()

    @property
    def state(self) -> str:
        if self.opened_at is None:
            return "closed"
        return "open" if self.clock() - self.opened_at < self.cooldown else "half-open"

    def check(self, what: str) -> None:
        with self._lock:
            if self.state == "open":
                assert self.opened_at is not None
                wait = self.cooldown - (self.clock() - self.opened_at)
                raise Unavailable(f"{self.name} circuit open after {self.failures} consecutive failures; "
                                  f"{what} not sent", self.name, max(1.0, wait))

    def success(self) -> None:
        with self._lock:
            self.failures, self.opened_at = 0, None

    def failure(self) -> None:
        with self._lock:
            self.failures += 1
            if self.state == "half-open" or self.failures >= self.threshold:
                self.opened_at = self.clock()


def _retryable(rs: RetryCallState) -> bool:
    e = rs.outcome.exception() if rs.outcome else None
    return isinstance(e, TransientError) and not isinstance(e, Unavailable)  # an open circuit isn't retried here


class PayerHttp:
    def __init__(self, base_url: str, timeout: float = 15.0, *, max_attempts: int = 3,
                 transport: httpx.BaseTransport | None = None, breaker: CircuitBreaker | None = None,
                 auth: httpx.Auth | None = None) -> None:
        self.base_url = base_url.rstrip("/")
        self.breaker = breaker or CircuitBreaker()
        self._http = httpx.Client(base_url=self.base_url, timeout=timeout, transport=transport, auth=auth)
        self._retry = retry(retry=_retryable, wait=_wait, stop=stop_after_attempt(max_attempts), reraise=True)

    def close(self) -> None:
        self._http.close()

    def post_json(self, path: str, body: dict[str, Any], *, content_type: str = FHIR_JSON,
                  retry: bool = True, timeout: float | None = None) -> dict[str, Any]:
        def once() -> dict[str, Any]:
            self.breaker.check(f"POST {path}")
            try:
                resp = self._http.post(path, json=body, timeout=timeout or httpx.USE_CLIENT_DEFAULT,
                                       headers={"Content-Type": content_type,
                                                "Accept": f"{FHIR_JSON}, application/json"})
                raise_for_fhir(resp)
            except (httpx.TimeoutException, httpx.TransportError) as e:
                self.breaker.failure()
                raise TransientError(f"POST {path}: {type(e).__name__}: {e}") from e
            except TransientError:  # 429 / 5xx from raise_for_fhir
                self.breaker.failure()
                raise
            except PermanentError:  # a 4xx is the request's fault: the dependency itself is up
                self.breaker.success()
                raise
            self.breaker.success()
            try:
                data = resp.json()
            except ValueError as e:
                raise PermanentError(f"POST {path}: response is not JSON") from e
            if not isinstance(data, dict):
                raise PermanentError(f"POST {path}: expected a JSON object, got {type(data).__name__}")
            return data

        with span("payer.post", **{"payer.operation": path}) as sp:
            out = self._retry(once)() if retry else once()
            set_attrs(sp, **{"http.status_code": 200})
            return out

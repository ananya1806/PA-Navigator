"""Typed, retrying FHIR R4 client (sync, httpx).

Maps HTTP outcomes onto the error taxonomy: timeouts, connection errors, 429 and 5xx are transient
(retried with backoff + jitter, honouring Retry-After); 404/410 is NotFound; other 4xx is permanent
(the OperationOutcome is kept for the human who reviews the escalation).
"""
from __future__ import annotations

from typing import Any

import httpx
from tenacity import (
    RetryCallState,
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_random_exponential,
)

from navigator.errors import NotFoundError, PermanentError, TransientError

FHIR_JSON = "application/fhir+json"


def _wait(state: RetryCallState) -> float:
    exc = state.outcome.exception() if state.outcome else None
    if isinstance(exc, TransientError) and exc.retry_after_seconds:
        return min(exc.retry_after_seconds, 30.0)
    return float(wait_random_exponential(multiplier=0.5, max=8)(state))


def raise_for_fhir(resp: httpx.Response) -> None:
    if resp.status_code < 400:
        return
    detail = resp.text[:2000]
    if resp.status_code in (404, 410):
        raise NotFoundError(f"{resp.request.method} {resp.request.url} -> {resp.status_code}: {detail}",
                            resp.status_code)
    if resp.status_code == 429 or resp.status_code >= 500:
        retry_after = resp.headers.get("Retry-After")
        ra = float(retry_after) if retry_after and retry_after.isdigit() else None
        raise TransientError(f"{resp.request.method} {resp.request.url} -> {resp.status_code}", ra)
    raise PermanentError(f"{resp.request.method} {resp.request.url} -> {resp.status_code}: {detail}",
                         resp.status_code)


class FhirClient:
    def __init__(self, base_url: str, timeout: float = 15.0, *, max_attempts: int = 4,
                 transport: httpx.BaseTransport | None = None, headers: dict[str, str] | None = None) -> None:
        self.base_url = base_url.rstrip("/")
        self._http = httpx.Client(
            base_url=self.base_url, timeout=timeout, transport=transport,
            headers={"Accept": FHIR_JSON, **(headers or {})},
        )
        self._retry = retry(
            retry=retry_if_exception_type(TransientError), wait=_wait,
            stop=stop_after_attempt(max_attempts), reraise=True,
        )

    def close(self) -> None:
        self._http.close()

    def _send(self, method: str, url: str, **kw: Any) -> httpx.Response:
        def once() -> httpx.Response:
            try:
                resp = self._http.request(method, url, **kw)
            except (httpx.TimeoutException, httpx.TransportError) as e:
                raise TransientError(f"{method} {url}: {type(e).__name__}: {e}") from e
            raise_for_fhir(resp)
            return resp

        return self._retry(once)()

    def read(self, resource_type: str, resource_id: str) -> dict[str, Any]:
        return self._send("GET", f"/{resource_type}/{resource_id}").json()  # type: ignore[no-any-return]

    def read_ref(self, reference: str) -> dict[str, Any]:
        """Read a relative reference like 'Patient/123'. Absolute or contained refs are refused."""
        parts = reference.split("/")
        if len(parts) != 2 or not all(parts) or reference.startswith(("http", "#")):
            raise PermanentError(f"unsupported reference form: {reference!r}")
        return self.read(parts[0], parts[1])

    def search(self, resource_type: str, params: dict[str, str], max_pages: int = 10) -> list[dict[str, Any]]:
        """Search and follow `next` links. Returns the matched resources (search mode 'match')."""
        out: list[dict[str, Any]] = []
        bundle = self._send("GET", f"/{resource_type}", params=params).json()
        for page in range(max_pages):
            for e in bundle.get("entry", []):
                if e.get("search", {}).get("mode", "match") == "match" and "resource" in e:
                    out.append(e["resource"])
            nxt = next((link["url"] for link in bundle.get("link", []) if link.get("relation") == "next"), None)
            if not nxt or page == max_pages - 1:
                break
            bundle = self._send("GET", nxt).json()
        return out


class FhirAdminClient(FhirClient):
    """Write-capable client for setup scripts ONLY (loading synthetic data, registering subscriptions).

    The Navigator runtime never constructs this class: it holds the read-only FhirClient, so the
    system's code paths have no way to write to the EHR.
    """

    def put(self, resource: dict[str, Any]) -> dict[str, Any]:
        rt, rid = resource["resourceType"], resource["id"]
        return self._send("PUT", f"/{rt}/{rid}", json=resource,  # type: ignore[no-any-return]
                          headers={"Content-Type": FHIR_JSON}).json()

    def transaction(self, bundle: dict[str, Any]) -> dict[str, Any]:
        return self._send("POST", "", json=bundle,  # type: ignore[no-any-return]
                          headers={"Content-Type": FHIR_JSON}).json()

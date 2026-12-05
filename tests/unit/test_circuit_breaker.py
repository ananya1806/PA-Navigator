import httpx
import pytest

from navigator.errors import PermanentError, TransientError, Unavailable
from navigator.payer.http import CircuitBreaker, PayerHttp


class Clock:
    t = 0.0

    def __call__(self) -> float:
        return self.t


def payer(status: list[int], clock: Clock) -> tuple[PayerHttp, list[int]]:
    sent: list[int] = []

    def handler(req: httpx.Request) -> httpx.Response:
        sent.append(1)
        code = status[0] if len(status) == 1 else status.pop(0)
        return httpx.Response(code, json={"resourceType": "OperationOutcome"} if code >= 400 else {"ok": True})

    http = PayerHttp("http://payer.test", max_attempts=1, transport=httpx.MockTransport(handler),
                     breaker=CircuitBreaker("payer", threshold=3, cooldown=30, clock=clock))
    return http, sent


def test_opens_after_consecutive_failures_and_fails_fast() -> None:
    clock = Clock()
    http, sent = payer([503], clock)
    for _ in range(3):
        with pytest.raises(TransientError):
            http.post_json("/fhir/Claim/$inquire", {})
    with pytest.raises(Unavailable) as e:
        http.post_json("/fhir/Claim/$inquire", {})
    assert len(sent) == 3                       # the 4th call never left the process
    assert e.value.dependency == "payer" and 1 <= e.value.retry_after_seconds <= 30
    assert e.value.sub_status == "payer_unavailable"


def test_half_open_trial_closes_on_success_and_reopens_on_failure() -> None:
    clock = Clock()
    http, sent = payer([503, 503, 503, 503, 200, 200], clock)
    for _ in range(3):
        with pytest.raises(TransientError):
            http.post_json("/x", {})
    clock.t = 31                                # cooldown over: one trial
    with pytest.raises(TransientError):
        http.post_json("/x", {})                # the trial fails: open again at once
    assert http.breaker.state == "open"
    clock.t = 62
    assert http.post_json("/x", {}) == {"ok": True} and http.breaker.state == "closed"
    assert http.post_json("/x", {}) == {"ok": True}


def test_a_4xx_is_the_requests_fault_not_an_outage() -> None:
    clock = Clock()
    http, _ = payer([422], clock)
    for _ in range(5):
        with pytest.raises(PermanentError):
            http.post_json("/x", {})
    assert http.breaker.state == "closed"


def test_retries_stop_when_the_circuit_opens() -> None:
    clock = Clock()
    sent: list[int] = []
    http = PayerHttp("http://payer.test", max_attempts=5,
                     transport=httpx.MockTransport(lambda r: sent.append(1) or httpx.Response(503, json={})),
                     breaker=CircuitBreaker("payer", threshold=2, cooldown=30, clock=clock))
    with pytest.raises(Unavailable):
        http.post_json("/x", {})
    assert len(sent) == 2   # two failures opened it; the remaining retries were not attempted

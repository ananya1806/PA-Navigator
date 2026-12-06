from fastapi.testclient import TestClient
from sqlalchemy import text

from navigator.api.app import create_app
from navigator.config import Settings

S = Settings(webhook_secret="s3cret")


def _client(db):
    return TestClient(create_app(db, S))


def _ack(resp) -> str:
    """The EHR webhook answers with a FHIR OperationOutcome (HAPI retries anything else)."""
    assert resp.headers["content-type"].startswith("application/fhir+json")
    body = resp.json()
    assert body["resourceType"] == "OperationOutcome"
    return body["issue"][0]["diagnostics"]


def test_webhook_requires_secret(db) -> None:
    c = _client(db)
    assert c.put("/webhooks/ehr/DeviceRequest/o1", json={}).status_code == 401
    assert c.put("/webhooks/ehr/DeviceRequest/o1", json={}, headers={"X-Webhook-Secret": "nope"}).status_code == 401


def test_webhook_queues_hint_and_dedupes_by_version(db) -> None:
    c = _client(db)
    h = {"X-Webhook-Secret": "s3cret"}
    body = {"resourceType": "DeviceRequest", "id": "o1", "meta": {"versionId": "1"}}
    assert _ack(c.put("/webhooks/ehr/DeviceRequest/o1", json=body, headers=h)) == "queued"
    for _ in range(4):
        assert _ack(c.put("/webhooks/ehr/DeviceRequest/o1", json=body, headers=h)) == "duplicate"
    with db() as s:
        assert s.execute(text("SELECT count(*) FROM outbox")).scalar() == 1


def test_webhook_ignores_other_types_and_rejects_bad_ids(db) -> None:
    c = _client(db)
    h = {"X-Webhook-Secret": "s3cret"}
    assert _ack(c.put("/webhooks/ehr/Patient/1", json={}, headers=h)).startswith("ignored")
    assert _ack(c.post("/webhooks/ehr", headers=h)) == "ignored"
    assert c.put("/webhooks/ehr/DeviceRequest/" + "x" * 80, json={}, headers=h).status_code == 400

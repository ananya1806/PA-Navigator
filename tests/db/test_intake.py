import threading

from sqlalchemy import func, select, text

from navigator.audit.chain import verify
from navigator.db.models import Case, CaseEvent
from navigator.intake.handler import handle_order_changed
from tests.fakes import FakeEhr, device_request

W = {"E0424", "E0431"}
P = {"resourceType": "DeviceRequest", "id": "o1"}


def _handle(db, ehr, payload=P):
    with db() as s, s.begin():
        return handle_order_changed(s, ehr, payload, W)


def _count(db, model=Case):
    with db() as s:
        return s.execute(select(func.count()).select_from(model)).scalar()


def test_new_eligible_order_creates_one_case_and_workflow_event(db) -> None:
    ehr = FakeEhr()
    ehr.upsert(device_request())
    out = _handle(db, ehr)
    assert out.action == "created"
    with db() as s:
        case = s.execute(select(Case)).scalar_one()
        assert (case.order_ref, case.patient_ref, case.coverage_ref, case.service_code, case.status) == (
            "DeviceRequest/o1", "Patient/p1", "Coverage/c1", "E0424", "RECEIVED")
        assert s.execute(text("SELECT topic FROM outbox")).scalars().all() == ["case.created"]
        assert verify(s).ok


def test_five_duplicate_notifications_yield_exactly_one_case(db) -> None:
    ehr = FakeEhr()
    ehr.upsert(device_request())
    outcomes = [_handle(db, ehr).action for _ in range(5)]
    assert outcomes == ["created"] + ["duplicate"] * 4
    assert _count(db) == 1
    with db() as s:
        assert s.execute(text("SELECT count(*) FROM outbox WHERE topic='case.created'")).scalar() == 1


def test_concurrent_duplicate_notifications_yield_exactly_one_case(db) -> None:
    ehr = FakeEhr()
    ehr.upsert(device_request())
    barrier = threading.Barrier(5)
    results: list[str] = []

    def go() -> None:
        barrier.wait()
        results.append(_handle(db, ehr).action)

    threads = [threading.Thread(target=go) for _ in range(5)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(results).count("created") == 1
    assert _count(db) == 1


def test_order_revision_is_an_event_not_a_new_case(db) -> None:
    ehr = FakeEhr()
    ehr.upsert(device_request())
    _handle(db, ehr)
    o = device_request()
    o["note"] = [{"text": "2 L/min continuous"}]
    ehr.upsert(o)
    assert _handle(db, ehr).action == "revised"
    assert _count(db) == 1
    with db() as s:
        assert s.execute(select(Case.order_version)).scalar() == "2"
        assert "order_revised" in s.execute(select(CaseEvent.event)).scalars().all()


def test_ineligible_order_is_ignored_and_audited(db) -> None:
    ehr = FakeEhr()
    ehr.upsert(device_request(code="K0001"))
    out = _handle(db, ehr)
    assert out.action == "ignored" and "not in watched" in (out.reason or "")
    assert _count(db) == 0
    with db() as s:
        assert s.execute(text("SELECT action FROM audit_log")).scalars().all() == ["intake.ignored"]


def test_notification_payload_is_never_trusted(db) -> None:
    """Webhook said 'active E0424', but the EHR's current state is a draft: we follow the EHR."""
    ehr = FakeEhr()
    ehr.upsert(device_request(status="draft"))
    assert _handle(db, ehr, {**P, "versionHint": "1"}).action == "ignored"


def test_deleted_order_on_existing_case_is_recorded(db) -> None:
    ehr = FakeEhr()
    ehr.upsert(device_request())
    _handle(db, ehr)
    ehr.delete("DeviceRequest/o1")
    assert _handle(db, ehr).action == "order_missing"
    with db() as s:
        assert "order_missing" in s.execute(select(CaseEvent.event)).scalars().all()

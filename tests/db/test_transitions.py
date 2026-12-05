import uuid

import pytest

from navigator.db.models import Case
from navigator.errors import InvariantViolation
from navigator.workflow.transitions import allowed, transition


def make_case(db, status: str) -> uuid.UUID:
    cid = uuid.uuid4()
    with db() as s, s.begin():
        s.add(Case(id=cid, order_ref=f"DeviceRequest/{cid}", order_version="1", service_code="E0424", status=status))
    return cid


def test_escalation_reachable_from_every_non_terminal_state() -> None:
    for st in ("RECEIVED", "DOCS_IN_PROGRESS", "AWAITING_APPROVAL", "SUBMITTING", "PENDED", "DENIED"):
        assert allowed(st, "ESCALATED")
    for st in ("CLOSED_NO_PA", "CLOSED_APPROVED", "CANCELLED_BY_HUMAN", "ESCALATED"):
        assert not allowed(st, "ESCALATED")


def test_agents_cannot_deny_close_or_cancel(db) -> None:
    cid = make_case(db, "SUBMITTED")
    with db() as s, s.begin(), pytest.raises(InvariantViolation):
        transition(s, cid, "SUBMITTED", "DENIED", "agent:policy_critic")


def test_only_the_commit_service_records_a_submission(db) -> None:
    cid = make_case(db, "SUBMITTING")
    with db() as s, s.begin(), pytest.raises(InvariantViolation):
        transition(s, cid, "SUBMITTING", "SUBMITTED", "service:workflow")


def test_submitting_requires_an_approved_bundle(db) -> None:
    cid = make_case(db, "AWAITING_APPROVAL")
    with db() as s, s.begin(), pytest.raises(InvariantViolation, match="no bundle"):
        transition(s, cid, "AWAITING_APPROVAL", "SUBMITTING", "user:dr.lee")


def test_transition_is_compare_and_set(db) -> None:
    cid = make_case(db, "RECEIVED")
    with db() as s, s.begin():
        transition(s, cid, "RECEIVED", "ELIGIBILITY_CHECKED", "service:workflow")
    with db() as s, s.begin(), pytest.raises(InvariantViolation, match="concurrent"):
        transition(s, cid, "RECEIVED", "ELIGIBILITY_CHECKED", "service:workflow")


def test_skipping_states_is_refused(db) -> None:
    cid = make_case(db, "RECEIVED")
    with db() as s, s.begin(), pytest.raises(InvariantViolation, match="not allowed"):
        transition(s, cid, "RECEIVED", "AWAITING_APPROVAL", "service:workflow")

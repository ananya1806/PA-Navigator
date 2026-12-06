"""Commit Service: exactly-once submission semantics (§5.3, query before retry)."""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select, text

from navigator.commit.service import handle_submit
from navigator.db.models import Submission
from navigator.errors import InvariantViolation, TransientError
from tests.workflow.conftest import Harness


def ready_to_submit(h: Harness) -> tuple[uuid.UUID, dict[str, str]]:
    cid = h.new_case()
    h.runner.run(cid)
    h.approve(cid)
    h.runner.run(cid)
    [payload] = h.outbox("commit.submit")
    return cid, payload


def attempts(h: Harness, cid: uuid.UUID) -> list[Submission]:
    with h.factory() as s:
        q = select(Submission).where(Submission.case_id == cid).order_by(Submission.attempt)
        return list(s.execute(q).scalars())


def submit(h: Harness, payload: dict[str, str]) -> str:
    return handle_submit(h.factory, h.payer, h.settings, payload)  # type: ignore[arg-type]


def test_lost_response_is_adopted_via_inquire_not_resubmitted(harness: Harness) -> None:
    h = harness
    h.payer.pas_script = ["timeout_after_store"]  # payer stored it; we never saw the answer
    cid, payload = ready_to_submit(h)
    with pytest.raises(TransientError):
        submit(h, payload)
    [open_attempt] = attempts(h, cid)
    assert open_attempt.http_status is None  # recorded BEFORE the call: outcome unknown

    assert submit(h, payload) == "adopted A1 from $inquire"
    assert h.payer.submits == 1 and h.payer.inquiries == 1  # no duplicate PA request
    assert h.status(cid) == "SUBMITTED"


def test_timeout_with_nothing_on_file_resubmits_once(harness: Harness) -> None:
    h = harness
    h.payer.pas_script = ["timeout", "A1"]
    cid, payload = ready_to_submit(h)
    with pytest.raises(TransientError):
        submit(h, payload)
    assert submit(h, payload) == "submitted: A1"
    assert [a.attempt for a in attempts(h, cid)] == [1, 2]
    assert h.payer.inquiries == 1 and h.payer.submits == 2


def test_inquire_match_on_someone_elses_claim_is_not_adopted(harness: Harness) -> None:
    h = harness
    h.payer.pas_script = ["timeout", "A1"]
    h.payer.inquire_script = ["other"]  # query-by-example returns a different claim's response
    cid, payload = ready_to_submit(h)
    with pytest.raises(TransientError):
        submit(h, payload)
    assert submit(h, payload) == "submitted: A1"  # resubmitted rather than adopting the wrong answer
    assert attempts(h, cid)[-1].payer_claim_id != "cr-some-o-A1"


def test_payer_rejection_escalates_with_the_error(harness: Harness) -> None:
    h = harness
    h.payer.pas_script = ["reject"]
    cid, payload = ready_to_submit(h)
    assert submit(h, payload) == "escalated: payer rejected"
    assert h.status(cid) == "ESCALATED"
    [a] = attempts(h, cid)
    assert a.http_status == 422 and "OperationOutcome" in a.response_json["error"]  # type: ignore[index]


def test_operation_failure_escalates_with_the_payers_issues(harness: Harness) -> None:
    """Inferno PAS 11.6: a non-2xx with an OperationOutcome. The case says what the payer objected to."""
    h = harness
    h.payer.pas_script = ["bad_request"]
    cid, payload = ready_to_submit(h)
    assert submit(h, payload) == "escalated: payer rejected"
    assert "HTTP 400): error required: Claim.insurance is missing" in h.last_event_reason(cid)
    [a] = attempts(h, cid)
    assert a.http_status == 400 and "OperationOutcome" in a.response_json["error"]  # type: ignore[index]


def test_processing_errors_escalate_and_name_the_errors(harness: Harness) -> None:
    """Inferno PAS 11.7: ClaimResponse.error entries mean nothing was decided; never read as approval."""
    h = harness
    h.payer.pas_script = ["processing_error"]
    cid, payload = ready_to_submit(h)
    assert submit(h, payload) == "escalated: payer processing errors"
    assert h.status(cid) == "ESCALATED"
    assert "57 Invalid/Missing Date(s) of Service (itemSequence=1)" in h.last_event_reason(cid)


def test_attempts_exhausted_escalates(harness: Harness) -> None:
    h = harness
    h.payer.pas_script = ["timeout"] * 5
    cid, payload = ready_to_submit(h)
    for _ in range(h.settings.max_submit_attempts):
        with pytest.raises(TransientError):
            submit(h, payload)
    assert submit(h, payload) == "escalated: attempts exhausted"
    assert h.status(cid) == "ESCALATED"


def test_bundle_tampered_after_approval_is_refused(harness: Harness) -> None:
    h = harness
    cid, payload = ready_to_submit(h)
    with h.factory() as s, s.begin():  # someone edits the stored bundle after the human approved it
        s.execute(text("UPDATE pas_bundles SET bundle_json = jsonb_set(bundle_json, '{timestamp}', '\"2030-01-01\"')"
                       " WHERE case_id = :id"), {"id": cid})
    with pytest.raises(InvariantViolation):
        submit(h, payload)
    assert h.payer.submits == 0


def test_duplicate_commit_message_is_a_no_op(harness: Harness) -> None:
    h = harness
    cid, payload = ready_to_submit(h)
    assert submit(h, payload) == "submitted: A1"
    assert submit(h, payload).startswith("noop")
    assert h.payer.submits == 1


def test_inquire_refused_after_a_lost_response_escalates(harness: Harness) -> None:
    """Fail closed: if the payer won't say whether it got the claim, a person checks; no blind resubmit."""
    from navigator.errors import PermanentError

    h = harness
    h.payer.pas_script = ["timeout_after_store"]
    cid = h.new_case()
    h.runner.run(cid)
    h.approve(cid)
    h.runner.run(cid)
    [payload] = h.outbox("commit.submit")
    with pytest.raises(TransientError):
        handle_submit(h.factory, h.payer, h.settings, payload)  # type: ignore[arg-type]

    def refuse(_b: object) -> dict:
        raise PermanentError("POST /fhir/Claim/$inquire -> 400: member identifier required", 400)

    h.payer.inquire = refuse  # type: ignore[method-assign]
    assert handle_submit(h.factory, h.payer, h.settings, payload).startswith("escalated")  # type: ignore[arg-type]
    assert h.status(cid) == "ESCALATED" and h.payer.submits == 1

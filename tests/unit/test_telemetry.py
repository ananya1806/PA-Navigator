from opentelemetry.sdk.trace import Event, ReadableSpan
from opentelemetry.trace import Status, StatusCode

from navigator.telemetry import REDACTED, redact_span, scrub


def test_unlisted_attributes_are_redacted_and_listed_ones_scrubbed() -> None:
    raw = ReadableSpan(name="node.gather_evidence", attributes={
        "case.id": "c-1", "patient.name": "Ann Lee", "db.statement": "SELECT ... 'Ann Lee'",
        "llm.model": "fake/model contact grace.o@example.com", "llm.tokens_in": 120},
        events=[Event("exception", {"exception.type": "PermanentError",
                                    "exception.message": "note for MRN 000123 failed",
                                    "exception.stacktrace": "... Ann Lee ..."}),
                Event("log", {"message": "Ann Lee called"})],
        status=Status(StatusCode.ERROR, "call 555-123-4567 about Dr. Rivera"))
    s = redact_span(raw)
    assert s.attributes["case.id"] == "c-1" and s.attributes["llm.tokens_in"] == 120
    assert s.attributes["patient.name"] == REDACTED and s.attributes["db.statement"] == REDACTED
    assert s.attributes["llm.model"] == "fake/model contact [EMAIL]"
    assert s.attributes["redaction.count"] == 3
    exc, log = s.events
    assert dict(exc.attributes) == {"exception.type": "PermanentError"}
    assert dict(log.attributes) == {"message": REDACTED}
    assert s.status.description == "call [PHONE] about [PERSON]"


def test_scrub_patterns() -> None:
    assert scrub("SSN 123-45-6789, MRN: A12345") == "SSN [SSN], [ID]"

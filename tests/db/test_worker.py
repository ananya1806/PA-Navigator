from sqlalchemy import text

from navigator.config import Settings
from navigator.db import outbox
from navigator.errors import PermanentError, TransientError
from navigator.worker import Worker

S = Settings(outbox_max_attempts=3, outbox_lease_seconds=60)


def _enqueue(db, topic="t"):
    with db() as s, s.begin():
        outbox.enqueue(s, topic, {"x": 1})


def _ready_now(db):
    with db() as s, s.begin():
        s.execute(text("UPDATE outbox SET available_at = now() WHERE done_at IS NULL"))


def test_handler_side_effects_and_done_mark_commit_together(db) -> None:
    def handler(s, p):
        s.execute(text("INSERT INTO settings_flags(key, value, updated_by) VALUES ('k', 'v', 'test')"))

    _enqueue(db)
    Worker(db, {"t": handler}, S, "w1").run_once()
    with db() as s:
        assert s.execute(text("SELECT value FROM settings_flags WHERE key='k'")).scalar() == "v"
        assert s.execute(text("SELECT done_at IS NOT NULL FROM outbox")).scalar()


def test_failing_handler_rolls_back_its_side_effects(db) -> None:
    def handler(s, p):
        s.execute(text("INSERT INTO settings_flags(key, value, updated_by) VALUES ('k', 'v', 'test')"))
        raise TransientError("flaky")

    _enqueue(db)
    Worker(db, {"t": handler}, S, "w1").run_once()
    with db() as s:
        assert s.execute(text("SELECT count(*) FROM settings_flags WHERE key='k'")).scalar() == 0
        assert s.execute(text("SELECT done_at IS NULL AND last_error LIKE '%flaky%' FROM outbox")).scalar()


def test_transient_then_success(db) -> None:
    calls = []

    def handler(s, p):
        calls.append(1)
        if len(calls) < 3:
            raise TransientError("again")

    _enqueue(db)
    w = Worker(db, {"t": handler}, S, "w1")
    for _ in range(3):
        _ready_now(db)
        w.run_once()
    with db() as s:
        assert s.execute(text("SELECT done_at IS NOT NULL FROM outbox")).scalar()
        assert s.execute(text("SELECT count(*) FROM dead_letters")).scalar() == 0
    assert len(calls) == 3


def test_permanent_error_dead_letters_immediately_and_is_audited(db) -> None:
    def handler(s, p):
        raise PermanentError("bad request")

    _enqueue(db)
    Worker(db, {"t": handler}, S, "w1").run_once()
    with db() as s:
        assert s.execute(text("SELECT count(*) FROM dead_letters")).scalar() == 1
        assert s.execute(text("SELECT action FROM audit_log")).scalars().all() == ["outbox.dead_lettered"]


def test_unknown_topic_is_retried_then_dead_lettered_not_dropped(db) -> None:
    _enqueue(db, topic="nobody.listens")
    w = Worker(db, {}, S, "w1")
    for _ in range(S.outbox_max_attempts):
        _ready_now(db)
        w.run_once()
    with db() as s:
        assert s.execute(text("SELECT count(*) FROM dead_letters")).scalar() == 1


def test_an_outage_parks_the_message_without_spending_an_attempt(db) -> None:
    from navigator.errors import Unavailable

    def handler(s, p):
        raise Unavailable("payer circuit open", "payer", 45)

    _enqueue(db)
    w = Worker(db, {"t": handler}, S, "w1")
    for _ in range(5):                         # far more than outbox_max_attempts=3
        w.run_once()
        _ready_now(db)
    with db() as s:
        row = s.execute(text("SELECT attempts, done_at, last_error FROM outbox")).one()
        dead = s.execute(text("SELECT count(*) FROM dead_letters")).scalar()
    assert row.attempts == 0 and row.done_at is None and dead == 0
    assert row.last_error.startswith("parked: payer circuit open")

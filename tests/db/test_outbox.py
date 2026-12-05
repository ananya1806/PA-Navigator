import threading
import time

import pytest
from sqlalchemy import text

from navigator.db import outbox


def _enqueue(db, n=1, **kw):
    with db() as s, s.begin():
        for i in range(n):
            outbox.enqueue(s, "t", {"i": i}, **kw)


def test_dedupe_key_suppresses_duplicates(db) -> None:
    with db() as s, s.begin():
        assert outbox.enqueue(s, "t", {}, dedupe_key="k1") is True
        assert outbox.enqueue(s, "t", {}, dedupe_key="k1") is False
    with db() as s:
        assert s.execute(text("SELECT count(*) FROM outbox")).scalar() == 1


def test_concurrent_claimers_never_get_the_same_message(db) -> None:
    _enqueue(db, 40)
    got: dict[str, list[int]] = {}
    barrier = threading.Barrier(4)

    def worker(name: str) -> None:
        barrier.wait()
        ids: list[int] = []
        while True:
            with db() as s, s.begin():
                batch = outbox.claim(s, name, 3, 60)
            if not batch:
                break
            ids += [m.id for m in batch]
        got[name] = ids

    threads = [threading.Thread(target=worker, args=(f"w{i}",)) for i in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    all_ids = [i for ids in got.values() for i in ids]
    assert len(all_ids) == 40 and len(set(all_ids)) == 40


def test_expired_lease_is_reclaimed_and_slow_worker_cannot_complete(db) -> None:
    _enqueue(db)
    with db() as s, s.begin():
        [m] = outbox.claim(s, "slow", 1, lease_seconds=1)
    time.sleep(1.2)
    with db() as s, s.begin():
        [m2] = outbox.claim(s, "fast", 1, lease_seconds=60)
    assert m2.id == m.id and m2.attempts == 2
    with pytest.raises(outbox.LeaseLost), db() as s, s.begin():
        outbox.complete(s, m.id, "slow")
    with db() as s, s.begin():
        outbox.complete(s, m.id, "fast")


def test_transient_failure_schedules_retry_with_backoff(db) -> None:
    _enqueue(db)
    with db() as s, s.begin():
        [m] = outbox.claim(s, "w", 1, 60)
        assert outbox.fail(s, m, "w", "boom", permanent=False, max_attempts=5, retry_after=30) == "retry_scheduled"
    with db() as s, s.begin():
        assert outbox.claim(s, "w", 1, 60) == []  # not available yet
        row = s.execute(text("SELECT available_at > now() + interval '25 seconds' AS later, locked_by "
                             "FROM outbox")).one()
        assert row.later and row.locked_by is None


@pytest.mark.parametrize(("permanent", "attempts_before"), [(True, 0), (False, 4)])
def test_permanent_or_exhausted_failures_dead_letter(db, permanent: bool, attempts_before: int) -> None:
    _enqueue(db)
    with db() as s, s.begin():
        s.execute(text("UPDATE outbox SET attempts = :a"), {"a": attempts_before})
        [m] = outbox.claim(s, "w", 1, 60)
        assert outbox.fail(s, m, "w", "bad", permanent=permanent, max_attempts=5) == "dead_lettered"
    with db() as s:
        assert s.execute(text("SELECT count(*) FROM dead_letters")).scalar() == 1
        assert s.execute(text("SELECT done_at IS NOT NULL FROM outbox")).scalar()


def test_backoff_has_full_jitter_and_cap() -> None:
    samples = [outbox.backoff_seconds(10, base=1, cap=60) for _ in range(200)]
    assert all(0 <= x <= 60 for x in samples) and max(samples) > 30

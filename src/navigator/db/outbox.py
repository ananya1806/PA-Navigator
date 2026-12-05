"""Transactional outbox with leased, SKIP LOCKED claiming.

Delivery is at-least-once; handlers must be idempotent. Guarantees:
- enqueue() runs inside the caller's transaction, so an event exists if and only if the state change
  that produced it committed.
- claim() hands each ready message to exactly one worker at a time (FOR UPDATE SKIP LOCKED + lease).
- complete() succeeds only if this worker still holds the lease. If the lease expired and another
  worker re-claimed the message, the slow worker's transaction rolls back instead of double-applying.
"""
from __future__ import annotations

import random
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import func, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from navigator.db.models import DeadLetter, OutboxMessage


@dataclass(frozen=True)
class Claimed:
    id: int
    topic: str
    payload: dict[str, Any]
    attempts: int


def enqueue(session: Session, topic: str, payload: dict[str, Any], dedupe_key: str | None = None,
            delay_seconds: float = 0) -> bool:
    """Insert an event. Returns False if dedupe_key was already seen (duplicate suppressed)."""
    stmt = insert(OutboxMessage).values(
        topic=topic, payload=payload, dedupe_key=dedupe_key,
        available_at=func.now() + timedelta(seconds=delay_seconds),
    )
    if dedupe_key is not None:
        stmt = stmt.on_conflict_do_nothing(index_elements=["dedupe_key"])
    # RETURNING is the reliable signal: rowcount is -1 for INSERT ... ON CONFLICT via this driver path.
    return session.execute(stmt.returning(OutboxMessage.id)).scalar() is not None


def claim(session: Session, worker_id: str, batch: int, lease_seconds: int,
          topics: list[str] | None = None, exclude: list[str] | None = None) -> list[Claimed]:
    """Lease up to `batch` ready messages.

    `topics` restricts claiming to what a process owns; `exclude` keeps a process away from topics
    owned by another (the case worker excludes the Commit Service's topics, and still dead-letters
    any topic nobody handles, so wiring mistakes surface instead of rotting in the queue)."""
    rows = session.execute(
        text("""
            UPDATE outbox o
               SET locked_by = :w,
                   locked_until = now() + make_interval(secs => :lease),
                   attempts = o.attempts + 1
             WHERE o.id IN (
                   SELECT id FROM outbox
                    WHERE done_at IS NULL
                      AND available_at <= now()
                      AND (locked_until IS NULL OR locked_until < now())
                      AND (CAST(:topics AS text[]) IS NULL OR topic = ANY(CAST(:topics AS text[])))
                      AND (CAST(:excl AS text[]) IS NULL OR NOT topic = ANY(CAST(:excl AS text[])))
                    ORDER BY id
                    LIMIT :n
                    FOR UPDATE SKIP LOCKED)
         RETURNING o.id, o.topic, o.payload, o.attempts
        """),
        {"w": worker_id, "lease": lease_seconds, "n": batch, "topics": topics, "excl": exclude},
    ).all()
    return [Claimed(r.id, r.topic, r.payload, r.attempts) for r in sorted(rows, key=lambda r: r.id)]


class LeaseLost(Exception):
    pass


def complete(session: Session, msg_id: int, worker_id: str) -> None:
    res = session.execute(
        text("UPDATE outbox SET done_at = now(), locked_by = NULL, locked_until = NULL, last_error = NULL "
             "WHERE id = :id AND locked_by = :w AND done_at IS NULL"),
        {"id": msg_id, "w": worker_id},
    )
    if res.rowcount != 1:  # type: ignore[attr-defined]  # CursorResult on DML
        raise LeaseLost(f"outbox message {msg_id} is no longer leased by {worker_id}")


def backoff_seconds(attempts: int, base: float = 1.0, cap: float = 300.0) -> float:
    """Exponential backoff with full jitter."""
    return random.uniform(0, min(cap, base * (2 ** max(0, attempts - 1))))  # noqa: S311 - not crypto


def park(session: Session, msg: Claimed, worker_id: str, reason: str, seconds: float) -> None:
    """Put a message back until a dependency recovers, undoing the attempt its claim counted."""
    session.execute(
        text("UPDATE outbox SET available_at = now() + make_interval(secs => :d), locked_by = NULL, "
             "locked_until = NULL, attempts = GREATEST(attempts - 1, 0), last_error = :e "
             "WHERE id = :id AND locked_by = :w"),
        {"id": msg.id, "w": worker_id, "e": f"parked: {reason}"[:4000], "d": seconds},
    )


def fail(session: Session, msg: Claimed, worker_id: str, error: str, *, permanent: bool,
         max_attempts: int, retry_after: float | None = None) -> str:
    """Record a failed attempt. Returns 'dead_lettered' or 'retry_scheduled'."""
    if permanent or msg.attempts >= max_attempts:
        session.add(DeadLetter(outbox_id=msg.id, topic=msg.topic, payload=msg.payload, error=error[:4000],
                               attempts=msg.attempts))
        session.execute(
            text("UPDATE outbox SET done_at = now(), locked_by = NULL, locked_until = NULL, last_error = :e "
                 "WHERE id = :id AND locked_by = :w"),
            {"id": msg.id, "w": worker_id, "e": error[:4000]},
        )
        return "dead_lettered"
    delay = max(retry_after or 0.0, backoff_seconds(msg.attempts))
    session.execute(
        text("UPDATE outbox SET available_at = now() + make_interval(secs => :d), locked_by = NULL, "
             "locked_until = NULL, last_error = :e WHERE id = :id AND locked_by = :w"),
        {"id": msg.id, "w": worker_id, "e": error[:4000], "d": delay},
    )
    return "retry_scheduled"

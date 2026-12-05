"""Tamper-evident, append-only audit log: insert-then-seal.

Two steps, so audit writes never hold a global lock for the length of a business transaction:

1. append() INSERTs a row inside the caller's transaction with content_hash = SHA-256 of the row's
   fields. The audit row commits or rolls back atomically with the action it describes.
2. seal() runs in its own short transaction under an advisory lock. It takes committed, unsealed rows
   in seq order and links them: row_hash = SHA-256(prev_hash || content_hash), assigning chain_pos.
   Chain order is sealing order, so a slow transaction that commits late is simply sealed later.

verify() checks both layers: every row's content still matches its content_hash (catches edits
even before sealing), and the sealed rows form an unbroken chain (catches deletion, reordering,
and edits where the attacker also recomputed content_hash).

A DB trigger forbids UPDATE/DELETE/TRUNCATE, except the sealer filling the chain columns once.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.orm import Session, sessionmaker

from navigator.db.models import AuditEntry
from navigator.fhir.canonical import content_hash as _hash
from navigator.fhir.canonical import sha256_hex

GENESIS = "0" * 64
_SEAL_LOCK_KEY = 0x5A_4E_41_56  # "ZNAV"


@dataclass(frozen=True)
class AuditRecord:
    actor: str
    action: str
    case_id: uuid.UUID | None = None
    resource: str | None = None
    decision: str | None = None
    policy_ids: tuple[str, ...] = ()
    input_hash: str | None = None
    output_hash: str | None = None
    details: dict[str, Any] = field(default_factory=dict)


def _content(ts: datetime, actor: str, action: str, case_id: uuid.UUID | None, resource: str | None,
             decision: str | None, policy_ids: list[str] | tuple[str, ...], input_hash: str | None,
             output_hash: str | None, details: dict[str, Any]) -> str:
    return _hash({
        "ts": ts.astimezone(UTC).isoformat(),  # normalise: DB session timezone may differ
        "actor": actor, "action": action, "case_id": str(case_id) if case_id else None,
        "resource": resource, "decision": decision, "policy_ids": list(policy_ids),
        "input_hash": input_hash, "output_hash": output_hash, "details": details,
    })


def _entry_content(e: AuditEntry) -> str:
    return _content(e.ts, e.actor, e.action, e.case_id, e.resource, e.decision, e.policy_ids or [],
                    e.input_hash, e.output_hash, e.details or {})


def link_hash(prev_hash: str, content: str) -> str:
    return sha256_hex(f"{prev_hash}:{content}".encode())


def append(session: Session, rec: AuditRecord) -> AuditEntry:
    """Insert within the caller's transaction. No locks taken."""
    ts = datetime.now(UTC)
    entry = AuditEntry(
        ts=ts, actor=rec.actor, action=rec.action, case_id=rec.case_id, resource=rec.resource,
        decision=rec.decision, policy_ids=list(rec.policy_ids), input_hash=rec.input_hash,
        output_hash=rec.output_hash, details=rec.details,
        content_hash=_content(ts, rec.actor, rec.action, rec.case_id, rec.resource, rec.decision,
                              rec.policy_ids, rec.input_hash, rec.output_hash, rec.details),
    )
    session.add(entry)
    session.flush()
    return entry


def append_standalone(factory: sessionmaker[Session], rec: AuditRecord) -> None:
    """Insert in its own transaction: for denials and security events that must be recorded even
    when the surrounding business transaction rolls back."""
    with factory() as s, s.begin():
        append(s, rec)


def seal(factory: sessionmaker[Session], batch: int = 500) -> int:
    """Link committed, unsealed rows onto the chain. Safe to run concurrently (advisory lock)."""
    with factory() as s, s.begin():
        if not s.execute(text("SELECT pg_try_advisory_xact_lock(:k)"), {"k": _SEAL_LOCK_KEY}).scalar():
            return 0  # another sealer is running
        last = s.execute(select(AuditEntry.chain_pos, AuditEntry.row_hash)
                         .where(AuditEntry.chain_pos.is_not(None))
                         .order_by(AuditEntry.chain_pos.desc()).limit(1)).first()
        pos, prev = (last.chain_pos, last.row_hash) if last else (0, GENESIS)
        rows = s.execute(select(AuditEntry).where(AuditEntry.row_hash.is_(None))
                         .order_by(AuditEntry.seq).limit(batch)).scalars().all()
        now = datetime.now(UTC)
        for e in rows:
            pos += 1
            e.chain_pos, e.prev_hash, e.row_hash, e.sealed_at = pos, prev, link_hash(prev, e.content_hash), now
            prev = e.row_hash
        return len(rows)


@dataclass(frozen=True)
class VerifyResult:
    ok: bool
    rows_checked: int
    unsealed: int = 0
    first_bad_seq: int | None = None
    reason: str | None = None


def verify(session: Session) -> VerifyResult:
    n = unsealed = 0
    prev, expected_pos = GENESIS, 1
    sealed_rows = []
    for e in session.execute(select(AuditEntry).order_by(AuditEntry.seq)).scalars():
        n += 1
        if _entry_content(e) != e.content_hash:
            return VerifyResult(False, n, unsealed, e.seq, "row contents do not match content_hash")
        if e.row_hash is None:
            unsealed += 1
        else:
            sealed_rows.append(e)
    for e in sorted(sealed_rows, key=lambda r: r.chain_pos or 0):
        if e.chain_pos != expected_pos:
            return VerifyResult(False, n, unsealed, e.seq, f"chain gap: expected position {expected_pos}")
        if e.prev_hash != prev or link_hash(prev, e.content_hash) != e.row_hash:
            return VerifyResult(False, n, unsealed, e.seq, "chain link broken")
        prev, expected_pos = e.row_hash, expected_pos + 1
    return VerifyResult(True, n, unsealed)

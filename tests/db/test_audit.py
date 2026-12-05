import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from navigator.audit.chain import GENESIS, AuditRecord, append, append_standalone, seal, verify


def _write(db, n=3):
    with db() as s, s.begin():
        for i in range(n):
            append(s, AuditRecord(actor="test", action=f"a{i}", case_id=uuid.uuid4(), details={"i": i}))


def test_rows_are_sealed_into_a_linked_chain(db) -> None:
    _write(db)
    with db() as s:
        assert verify(s).unsealed == 3
    assert seal(db) == 3
    with db() as s:
        rows = s.execute(text("SELECT chain_pos, prev_hash, row_hash FROM audit_log ORDER BY chain_pos")).all()
        assert [r.chain_pos for r in rows] == [1, 2, 3] and rows[0].prev_hash == GENESIS
        assert all(rows[i].prev_hash == rows[i - 1].row_hash for i in range(1, 3))
        res = verify(s)
        assert res.ok and res.unsealed == 0
    _write(db, 2)
    assert seal(db) == 2
    with db() as s:
        assert verify(s).ok


@pytest.mark.parametrize("stmt", [
    "UPDATE audit_log SET action = 'x'",
    "DELETE FROM audit_log",
    "TRUNCATE audit_log",
])
@pytest.mark.parametrize("sealed", [False, True])
def test_audit_log_is_append_only(db, stmt: str, sealed: bool) -> None:
    _write(db, 1)
    if sealed:
        seal(db)
    with pytest.raises(DBAPIError, match="append-only"), db() as s, s.begin():
        s.execute(text(stmt))


def test_sealed_row_cannot_be_resealed(db) -> None:
    _write(db, 1)
    seal(db)
    with pytest.raises(DBAPIError, match="append-only"), db() as s, s.begin():
        s.execute(text("UPDATE audit_log SET row_hash = 'f' || row_hash"))


def test_edit_before_sealing_is_detected(db) -> None:
    _write(db, 3)
    with db() as s, s.begin():
        s.execute(text("SET LOCAL session_replication_role = replica"))  # superuser bypasses triggers
        s.execute(text("UPDATE audit_log SET decision = 'approved' WHERE seq = 2"))
    with db() as s:
        res = verify(s)
        assert not res.ok and res.first_bad_seq == 2 and "content_hash" in (res.reason or "")


def test_edit_with_recomputed_content_hash_after_sealing_breaks_chain(db) -> None:
    _write(db, 3)
    seal(db)
    with db() as s, s.begin():
        s.execute(text("SET LOCAL session_replication_role = replica"))
        s.execute(text("UPDATE audit_log SET content_hash = repeat('a', 64) WHERE seq = 2"))
    with db() as s:
        assert not verify(s).ok


def test_deleting_a_sealed_row_breaks_the_chain(db) -> None:
    _write(db, 4)
    seal(db)
    with db() as s, s.begin():
        s.execute(text("SET LOCAL session_replication_role = replica"))
        s.execute(text("DELETE FROM audit_log WHERE seq = 3"))
    with db() as s:
        res = verify(s)
        assert not res.ok and "gap" in (res.reason or "")


def test_standalone_append_inside_business_tx_does_not_deadlock_and_survives_rollback(db) -> None:
    """Regression: the first design held a global lock until commit, so this deadlocked."""
    class Boom(Exception):
        pass

    with pytest.raises(Boom), db() as s, s.begin():
        append(s, AuditRecord(actor="test", action="business.action"))
        append_standalone(db, AuditRecord(actor="test", action="security.denied"))
        raise Boom
    seal(db)
    with db() as s:
        assert s.execute(text("SELECT action FROM audit_log")).scalars().all() == ["security.denied"]
        assert verify(s).ok

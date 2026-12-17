from itertools import pairwise
from uuid import uuid4

import psycopg
import pytest

from memory_layer.audit.chain import GENESIS_HASH, AuditAction
from memory_layer.audit.log import NewEntry, append_entries, append_entry, iter_entries, verify_log
from memory_layer.storage.postgres import PostgresSession


def append_n(conn, n):
    session = PostgresSession(conn)
    return [
        append_entry(
            session,
            action=AuditAction.ADD,
            actor="test",
            memory_id=uuid4(),
            reason="unit test",
            payload={"confidence": 0.1 * i, "label": "naïve café"},
        )
        for i in range(n)
    ]


def test_appends_are_numbered_and_linked(conn):
    first, second, third = append_n(conn, 3)

    assert [first.seq, second.seq, third.seq] == [1, 2, 3]
    assert first.prev_hash == GENESIS_HASH
    assert second.prev_hash == first.hash
    assert third.prev_hash == second.hash


def test_entries_read_back_unchanged(conn, session):
    written = append_n(conn, 3)

    read = list(iter_entries(session))

    assert [e.hash for e in read] == [e.hash for e in written]
    assert read[2].payload == written[2].payload


def test_clean_log_verifies(conn, session):
    written = append_n(conn, 4)

    report = verify_log(session)

    assert report.ok
    assert report.entries_checked == 4
    assert report.head_hash == written[-1].hash


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE audit_log SET actor = 'someone else' WHERE seq = 1",
        "DELETE FROM audit_log WHERE seq = 1",
        "TRUNCATE audit_log",
    ],
)
def test_database_rejects_changes_to_the_log(conn, statement):
    append_n(conn, 2)

    with pytest.raises(psycopg.errors.RaiseException, match="append-only"), conn.transaction():
        conn.execute(statement)


def test_tampering_with_the_database_is_detected(conn, session):
    # Simulate someone with table-owner rights switching the guard off and editing a row.
    append_n(conn, 5)
    conn.execute("ALTER TABLE audit_log DISABLE TRIGGER audit_log_append_only")
    conn.execute(
        """UPDATE audit_log SET payload_json = jsonb_set(payload_json, '{confidence}', '0.99')
           WHERE seq = 3"""
    )

    report = verify_log(session)

    assert not report.ok
    assert report.first_break.seq == 3
    assert "altered" in report.first_break.reason


def test_deleting_a_row_is_detected(conn, session):
    append_n(conn, 5)
    conn.execute("ALTER TABLE audit_log DISABLE TRIGGER audit_log_append_only")
    conn.execute("DELETE FROM audit_log WHERE seq = 2")

    report = verify_log(session)

    assert report.first_break.seq == 3
    assert "missing" in report.first_break.reason


# --- Batches ---------------------------------------------------------------------------


def test_a_batch_continues_the_chain_and_verifies(conn, session):
    first = append_entry(session, action=AuditAction.ADD, actor="single")
    batch = append_entries(
        session, [NewEntry(AuditAction.ACCESS, "batch", user_id=f"u{i}") for i in range(5)]
    )
    last = append_entry(session, action=AuditAction.ADD, actor="single")

    assert [e.seq for e in batch] == [2, 3, 4, 5, 6]
    assert batch[0].prev_hash == first.hash
    assert all(b.prev_hash == a.hash for a, b in pairwise(batch))
    assert last.prev_hash == batch[-1].hash
    report = verify_log(session)
    assert report.ok and report.entries_checked == 7


def test_an_empty_batch_writes_nothing(conn, session):
    assert append_entries(session, []) == []
    assert verify_log(session).entries_checked == 0


def test_a_batch_in_a_failed_transaction_leaves_no_trace(conn, session):
    with pytest.raises(RuntimeError), conn.transaction():
        append_entries(session, [NewEntry(AuditAction.ADD, "t") for _ in range(3)])
        raise RuntimeError("the change this audits failed")

    assert verify_log(session).entries_checked == 0


def test_a_session_and_a_bare_connection_write_the_same_chain(conn):
    from memory_layer.storage.postgres import PostgresSession

    session = PostgresSession(conn)
    by_connection = append_entry(session, action=AuditAction.ADD, actor="connection")
    by_session = append_entry(session, action=AuditAction.ADD, actor="session")

    assert by_session.prev_hash == by_connection.hash
    assert [e.seq for e in session.audit.iter_entries()] == [1, 2]
    assert verify_log(session).ok

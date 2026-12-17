"""What forget used to leave (DB-002): when each message was sent, and a forgotten
user's connector names and last sync reports. Migration 0037."""

from datetime import UTC, datetime
from pathlib import Path

import psycopg
import pytest

from memory_layer.audit.chain import AuditAction
from memory_layer.audit.log import append_entry
from memory_layer.memory.connectors import SyncRun, create_connector, report_sync_run, set_status
from memory_layer.memory.forget import forget_user
from memory_layer.memory.models import Scope

ASHA = Scope(user_id="asha")
MIGRATION = (
    Path(__file__).parents[2] / "src/memory_layer/migrations/0037_forget_leftovers.sql"
).read_text()


def connectors(conn):
    return sorted(
        conn.execute(
            "SELECT name, status, last_sync, forgotten_at IS NOT NULL FROM connectors"
        ).fetchall()
    )


def test_forget_erases_every_connectors_name_and_last_sync(conn, session):
    inbox = create_connector(session, ASHA, type="gmail", name="Asha's inbox", actor="t")
    report_sync_run(
        session,
        inbox,
        SyncRun(started_at=datetime.now(UTC), finished_at=datetime.now(UTC), added=3),
        actor="t",
    )
    drive = create_connector(session, ASHA, type="gdrive", name="Asha's Drive", actor="t")
    set_status(session, drive, "disconnected", actor="t")  # stopped before the forget
    create_connector(session, Scope(user_id="ravi"), type="gmail", name="Ravi's inbox", actor="t")

    receipt = forget_user(session, "asha", reason="ticket", actor="t")

    assert receipt.connectors_disconnected == 1  # the Drive one was already stopped
    assert connectors(conn) == sorted(
        [
            ("Ravi's inbox", "active", None, False),
            ("forgotten", "disconnected", None, True),
            ("forgotten", "disconnected", None, True),
        ]
    )


def test_the_database_refuses_a_forgotten_row_that_keeps_any_of_it(conn, session):
    create_connector(session, ASHA, type="gmail", name="Asha's inbox", actor="t")
    forget_user(session, "asha", reason="ticket", actor="t")

    with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
        conn.execute("UPDATE connectors SET name = 'Asha again'")
    conn.execute(
        "INSERT INTO turns (user_id, message_id, role, content, said_at, forgotten_at) "
        "VALUES ('asha', 'm9', 'forgotten', NULL, NULL, now())"
    )
    with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
        conn.execute("UPDATE turns SET said_at = '8 May 2023' WHERE message_id = 'm9'")
    with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
        conn.execute("UPDATE turns SET role = 'Asha Rao' WHERE message_id = 'm9'")


def test_the_migration_cleans_up_what_earlier_forgets_left(conn, session):
    """Run its clean-up again on rows as an older release left them."""
    conn.execute("ALTER TABLE turns DROP CONSTRAINT turns_forgotten_means_purged")
    # An older forget: the connector disconnected with its name, and the FORGET entry
    # written in the same transaction.
    conn.execute(
        "INSERT INTO connectors (type, name, user_id, created_by, status, disconnected_at, "
        "last_sync) VALUES ('gmail', 'Asha''s inbox', 'asha', 't', 'disconnected', now(), "
        "'{\"added\": 3}')"
    )
    append_entry(session, action=AuditAction.FORGET, actor="t", user_id="asha", reason="old")
    # A connector stopped by hand, with no forget: it keeps its name.
    conn.execute(
        "INSERT INTO connectors (type, name, user_id, created_by, status, disconnected_at) "
        "VALUES ('gmail', 'Ravi''s inbox', 'ravi', 't', 'disconnected', "
        "now() - interval '1 day')"
    )
    conn.execute(
        "INSERT INTO turns (user_id, message_id, role, content, said_at, forgotten_at) "
        "VALUES ('asha', 'm1', 'Asha Rao', NULL, '8 May 2023', now())"
    )
    # The schema as it was before 0037: the old turn constraint, no forgotten_at.
    conn.execute(
        "ALTER TABLE turns ADD CONSTRAINT turns_forgotten_means_purged CHECK ("
        "(forgotten_at IS NULL) = (content IS NOT NULL) AND (forgotten_at IS NULL OR "
        "(embedding IS NULL AND sensitivity = '{}')))"
    )
    conn.execute("ALTER TABLE connectors DROP COLUMN forgotten_at")  # and its constraint

    conn.execute(MIGRATION)

    assert connectors(conn) == sorted(
        [
            ("Ravi's inbox", "disconnected", None, False),
            ("forgotten", "disconnected", None, True),
        ]
    )
    turn = conn.execute("SELECT role, said_at FROM turns WHERE message_id = 'm1'").fetchone()
    assert turn == ("forgotten", None)

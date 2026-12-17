"""The connectors table in Postgres: a list of the outside programs that push documents,
with no credentials. What a connector may do is decided in memory/connectors.py."""

from typing import Any
from uuid import UUID

import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from memory_layer.memory.models import Scope
from memory_layer.storage.base import ConnectorRepo

_COLUMNS = sql.SQL(
    """
    c.id, c.type, c.name, c.user_id, c.agent_id, c.session_id, c.status, c.created_by,
    c.created_at, c.updated_at, c.disconnected_at, c.last_sync_at, c.last_sync,
    coalesce((
        SELECT jsonb_object_agg(status, n) FROM (
            SELECT status, count(*) AS n FROM documents d
            WHERE d.connector_id = c.id GROUP BY status
        ) counts
    ), '{}') AS documents
"""
)


class PostgresConnectorRepo(ConnectorRepo):
    def __init__(self, conn: psycopg.Connection[Any]) -> None:
        self._conn = conn

    def insert(self, scope: Scope, *, type: str, name: str, created_by: str) -> UUID:
        row = self._conn.execute(
            "INSERT INTO connectors (type, name, user_id, agent_id, session_id, created_by) "
            "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
            (type, name, scope.user_id, scope.agent_id, scope.session_id, created_by),
        ).fetchone()
        assert row is not None
        return row[0]

    def get(self, connector_id: UUID) -> dict[str, Any] | None:
        with self._conn.cursor(row_factory=dict_row) as cur:
            return cur.execute(
                sql.SQL("SELECT {} FROM connectors c WHERE c.id = %s").format(_COLUMNS),
                (connector_id,),
            ).fetchone()

    def list_connectors(
        self, user_id: str, *, include_disconnected: bool, limit: int
    ) -> list[dict[str, Any]]:
        with self._conn.cursor(row_factory=dict_row) as cur:
            return cur.execute(
                sql.SQL(
                    "SELECT {} FROM connectors c "
                    "WHERE c.user_id = %s AND (%s OR c.status <> 'disconnected') "
                    "ORDER BY c.created_at DESC, c.id LIMIT %s"
                ).format(_COLUMNS),
                (user_id, include_disconnected, limit),
            ).fetchall()

    def set_status(self, connector_id: UUID, status: str) -> bool:
        row = self._conn.execute(
            """
            UPDATE connectors SET status = %(status)s, updated_at = now(),
                disconnected_at = CASE WHEN %(status)s = 'disconnected' THEN now() END
            WHERE id = %(id)s AND status <> 'disconnected' AND status <> %(status)s
            RETURNING id
            """,
            {"status": status, "id": connector_id},
        ).fetchone()
        return row is not None

    def record_sync(self, connector_id: UUID, counts: dict[str, Any]) -> None:
        self._conn.execute(
            "UPDATE connectors SET last_sync_at = now(), last_sync = %s, updated_at = now() "
            "WHERE id = %s",
            (Jsonb(counts), connector_id),
        )

    def disconnect_session(self, session_id: str, agent_id: str | None) -> list[UUID]:
        """As disconnect_user, for the session's connectors with no user id."""
        rows = self._conn.execute(
            """
            WITH before AS (
                SELECT id, status FROM connectors
                WHERE session_id = %(session)s AND user_id IS NULL
                  AND (%(agent)s::text IS NULL OR agent_id = %(agent)s) AND forgotten_at IS NULL
                FOR UPDATE
            )
            UPDATE connectors c
            SET name = 'forgotten', last_sync = NULL, forgotten_at = now(), updated_at = now(),
                disconnected_at = coalesce(c.disconnected_at, now()),
                status = 'disconnected'
            FROM before
            WHERE c.id = before.id
            RETURNING c.id, before.status <> 'disconnected'
            """,
            {"session": session_id, "agent": agent_id},
        ).fetchall()
        return sorted(row[0] for row in rows if row[1])

    def disconnect_user(self, user_id: str) -> list[UUID]:
        # Every connector of the user loses its name (often the person's, or their
        # mailbox) and last sync report, those disconnected before included; the ids
        # returned are the ones this disconnected.
        rows = self._conn.execute(
            """
            WITH before AS (
                SELECT id, status FROM connectors
                WHERE user_id = %s AND forgotten_at IS NULL
                FOR UPDATE
            )
            UPDATE connectors c
            SET name = 'forgotten', last_sync = NULL, forgotten_at = now(), updated_at = now(),
                disconnected_at = coalesce(c.disconnected_at, now()),
                status = 'disconnected'
            FROM before
            WHERE c.id = before.id
            RETURNING c.id, before.status <> 'disconnected'
            """,
            (user_id,),
        ).fetchall()
        return sorted(row[0] for row in rows if row[1])

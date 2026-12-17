"""The imports table in Postgres: which source versions were imported. Versioning and
reverting are decided in memory/imports.py."""

from collections.abc import Collection
from typing import Any
from uuid import UUID

import psycopg
from psycopg.rows import dict_row

from memory_layer.storage.base import ImportRepo


class PostgresImportRepo(ImportRepo):
    def __init__(self, conn: psycopg.Connection[Any]) -> None:
        self._conn = conn

    def insert_version(
        self,
        *,
        user_id: str,
        source_id: str,
        kind: str,
        version: str,
        message_ids: list[str],
        facts_extracted: int,
    ) -> UUID | None:
        row = self._conn.execute(
            """
            INSERT INTO imports (user_id, source_id, kind, version, message_ids, facts_extracted)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (user_id, source_id, version) WHERE reverted_at IS NULL DO NOTHING
            RETURNING id
            """,
            (user_id, source_id, kind, version, message_ids, facts_extracted),
        ).fetchone()
        return row[0] if row else None

    def current(self, user_id: str, source_id: str, version: str) -> UUID | None:
        row = self._conn.execute(
            "SELECT id FROM imports WHERE user_id = %s AND source_id = %s AND version = %s "
            "AND reverted_at IS NULL",
            (user_id, source_id, version),
        ).fetchone()
        return row[0] if row else None

    def imported_message_ids(self, user_id: str, source_id: str) -> Collection[str]:
        row = self._conn.execute(
            "SELECT coalesce(array_agg(DISTINCT m), '{}') FROM imports, unnest(message_ids) m "
            "WHERE user_id = %s AND source_id = %s AND reverted_at IS NULL",
            (user_id, source_id),
        ).fetchone()
        return set(row[0]) if row else set()

    def list_imports(
        self, user_id: str, *, kind: str | None, source_id: str | None, limit: int
    ) -> list[dict[str, Any]]:
        with self._conn.cursor(row_factory=dict_row) as cur:
            return cur.execute(
                """
                SELECT * FROM imports
                WHERE user_id = %s
                  AND (%s::text IS NULL OR kind = %s)
                  AND (%s::text IS NULL OR source_id = %s)
                ORDER BY imported_at DESC, id
                LIMIT %s
                """,
                (user_id, kind, kind, source_id, source_id, limit),
            ).fetchall()

    def mark_reverted(self, import_ids: list[UUID]) -> None:
        self._conn.execute(
            "UPDATE imports SET reverted_at = now() WHERE id = ANY(%s)",
            (import_ids,),
        )

    def forget_user(self, user_id: str) -> int:
        return self._conn.execute("DELETE FROM imports WHERE user_id = %s", (user_id,)).rowcount

    def all_message_ids(self, user_id: str) -> Collection[str]:
        row = self._conn.execute(
            "SELECT coalesce(array_agg(DISTINCT m), '{}') FROM imports, unnest(message_ids) m "
            "WHERE user_id = %s",
            (user_id,),
        ).fetchone()
        return set(row[0]) if row else set()

    def remember_forgotten(self, message_hashes: Collection[str]) -> None:
        if message_hashes:
            self._conn.execute(
                "INSERT INTO forgotten_import_messages (message_hash) "
                "SELECT unnest(%s::text[]) ON CONFLICT DO NOTHING",
                (sorted(message_hashes),),
            )

    def forgotten_among(self, message_hashes: Collection[str]) -> Collection[str]:
        if not message_hashes:
            return set()
        rows = self._conn.execute(
            "SELECT message_hash FROM forgotten_import_messages WHERE message_hash = ANY(%s)",
            (list(message_hashes),),
        ).fetchall()
        return {row[0] for row in rows}

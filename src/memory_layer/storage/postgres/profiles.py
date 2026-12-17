"""The profiles table in Postgres. What a profile says is decided in memory/profile.py."""

from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from memory_layer.connections import one
from memory_layer.storage.base import ProfileRepo


class PostgresProfileRepo(ProfileRepo):
    def __init__(self, conn: psycopg.Connection[Any]) -> None:
        self._conn = conn

    def upsert(
        self,
        user_id: str,
        *,
        lines: list[dict[str, Any]],
        model: str,
        prompt_version: str,
        memories_read: int,
    ) -> int:
        written = self._conn.execute(
            """
            INSERT INTO profiles (user_id, version, lines, model, prompt_version, memories_read)
            VALUES (%s, 1, %s, %s, %s, %s)
            ON CONFLICT (user_id) DO UPDATE SET
                version = profiles.version + 1, lines = EXCLUDED.lines, model = EXCLUDED.model,
                prompt_version = EXCLUDED.prompt_version,
                memories_read = EXCLUDED.memories_read, created_at = now()
            RETURNING version
            """,
            (user_id, Jsonb(lines), model, prompt_version, memories_read),
        )
        (version,) = one(written)
        return version

    def get(self, user_id: str) -> dict[str, Any] | None:
        with self._conn.cursor(row_factory=dict_row) as cur:
            return cur.execute("SELECT * FROM profiles WHERE user_id = %s", (user_id,)).fetchone()

    def delete(self, user_id: str) -> bool:
        return (
            self._conn.execute("DELETE FROM profiles WHERE user_id = %s", (user_id,)).rowcount > 0
        )

    def lines(self, user_id: str) -> list[dict[str, Any]] | None:
        row = self._conn.execute(
            "SELECT lines FROM profiles WHERE user_id = %s", (user_id,)
        ).fetchone()
        return row[0] if row else None

    def rewrite_lines(self, user_id: str, lines: list[dict[str, Any]]) -> None:
        self._conn.execute(
            "UPDATE profiles SET lines = %s WHERE user_id = %s",
            (Jsonb(lines), user_id),
        )

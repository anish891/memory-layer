"""The jobs table (memory/jobs.py decides what a job does)."""

from typing import Any
from uuid import UUID

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from memory_layer.storage.base import JobRepo


class PostgresJobRepo(JobRepo):
    def __init__(self, conn: psycopg.Connection[Any]) -> None:
        self._conn = conn

    def insert(
        self,
        *,
        kind: str,
        user_id: str | None,
        actor: str,
        request: dict[str, Any],
        data: bytes | None,
        started_seq: int,
    ) -> UUID:
        row = self._conn.execute(
            "INSERT INTO jobs (kind, user_id, actor, request, data, started_seq) "
            "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
            (kind, user_id, actor, Jsonb(request), data, started_seq),
        ).fetchone()
        assert row is not None
        return row[0]

    def claim(
        self, *, job_id: UUID | None, waited_seconds: float, stale_seconds: float
    ) -> dict[str, Any] | None:
        with self._conn.cursor(row_factory=dict_row) as cur:
            return cur.execute(
                """
                UPDATE jobs SET status = 'running', attempts = attempts + 1, started_at = now()
                WHERE id = (
                    SELECT id FROM jobs
                    WHERE (%(id)s::uuid IS NULL OR id = %(id)s)
                      AND ((status = 'queued'
                            AND created_at <= now() - make_interval(secs => %(waited)s))
                        OR (status = 'running'
                            AND started_at < now() - make_interval(secs => %(stale)s)))
                    ORDER BY created_at
                    FOR UPDATE SKIP LOCKED
                    LIMIT 1
                )
                RETURNING id, kind, user_id, actor, request, data, started_seq, attempts
                """,
                {"id": job_id, "waited": waited_seconds, "stale": stale_seconds},
            ).fetchone()

    def finish(
        self, job_id: UUID, *, status: str, result: dict[str, Any] | None, error: str | None
    ) -> None:
        # The request and any file go: they hold what the user said or sent.
        self._conn.execute(
            "UPDATE jobs SET status = %s, result = %s, error = %s, finished_at = now(), "
            "request = '{}'::jsonb, data = NULL WHERE id = %s",
            (status, Jsonb(result) if result is not None else None, error, job_id),
        )

    def requeue(self, job_id: UUID, *, error: str) -> None:
        self._conn.execute(
            "UPDATE jobs SET status = 'queued', error = %s, started_at = NULL WHERE id = %s",
            (error, job_id),
        )

    def get(self, job_id: UUID) -> dict[str, Any] | None:
        with self._conn.cursor(row_factory=dict_row) as cur:
            return cur.execute(
                "SELECT id, kind, user_id, actor, status, attempts, result, error, "
                "created_at, started_at, finished_at FROM jobs WHERE id = %s",
                (job_id,),
            ).fetchone()

    def forget_user(self, user_id: str) -> int:
        cur = self._conn.execute(
            """
            UPDATE jobs SET
                request = '{}'::jsonb, data = NULL, result = NULL,
                status = CASE WHEN status = 'queued' THEN 'cancelled' ELSE status END,
                error = CASE WHEN status = 'queued' THEN 'the user was forgotten' ELSE error END,
                finished_at = CASE WHEN status = 'queued' THEN now() ELSE finished_at END
            WHERE user_id = %s
            """,
            (user_id,),
        )
        return cur.rowcount

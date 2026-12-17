from typing import Any, Literal

import psycopg
from psycopg.types.json import Jsonb

from memory_layer.connections import one

Begun = Literal["new", "running", "done", "mismatch"]


class PostgresIdempotencyRepo:
    def __init__(self, conn: psycopg.Connection[Any]) -> None:
        self._conn = conn

    def begin(
        self,
        caller: str,
        key: str,
        *,
        user_id: str | None,
        request_hash: str,
        stale_seconds: float,
    ) -> tuple[Begun, dict[str, Any] | None]:
        inserted = self._conn.execute(
            """
            INSERT INTO idempotent_requests (caller, key, user_id, request_hash, status)
            VALUES (%s, %s, %s, %s, 'running')
            ON CONFLICT (caller, key) DO NOTHING
            RETURNING 1
            """,
            (caller, key, user_id, request_hash),
        ).fetchone()
        if inserted:
            return "new", None
        status, stored_hash, response, stale = one(
            self._conn.execute(
                """
                SELECT status, request_hash, response,
                       created_at < now() - make_interval(secs => %s)
                FROM idempotent_requests WHERE caller = %s AND key = %s FOR UPDATE
                """,
                (stale_seconds, caller, key),
            )
        )
        if stored_hash != request_hash:
            return "mismatch", None
        if status == "done":
            return "done", response
        if stale:  # the first request's process is gone: this one takes over
            self._conn.execute(
                "UPDATE idempotent_requests SET created_at = now() WHERE caller = %s AND key = %s",
                (caller, key),
            )
            return "new", None
        return "running", None

    def finish(self, caller: str, key: str, response: dict[str, Any]) -> None:
        self._conn.execute(
            """
            UPDATE idempotent_requests
            SET status = 'done', response = %s, finished_at = now()
            WHERE caller = %s AND key = %s
            """,
            (Jsonb(response), caller, key),
        )

    def abandon(self, caller: str, key: str) -> None:
        self._conn.execute(
            "DELETE FROM idempotent_requests WHERE caller = %s AND key = %s AND status = 'running'",
            (caller, key),
        )

    def forget_user(self, user_id: str) -> int:
        return self._conn.execute(
            "DELETE FROM idempotent_requests WHERE user_id = %s", (user_id,)
        ).rowcount

    def expire(self, older_than_hours: float) -> int:
        return self._conn.execute(
            "DELETE FROM idempotent_requests WHERE created_at < now() - %s * interval '1 hour'",
            (older_than_hours,),
        ).rowcount

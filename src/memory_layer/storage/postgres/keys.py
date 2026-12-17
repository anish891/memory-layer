"""The api_keys table in Postgres. Hashing, roles and prefixes are decided in auth.py."""

from datetime import datetime
from typing import Any

import psycopg

from memory_layer.storage.base import ActiveKey, KeyRepo, StoredKey


class PostgresKeyRepo(KeyRepo):
    def __init__(self, conn: psycopg.Connection[Any]) -> None:
        self._conn = conn

    def insert(
        self,
        *,
        key_id: str,
        name: str,
        secret_hash: str,
        role: str,
        user_prefix: str | None,
        deny_sensitivity: list[str],
        access: str = "erase",
        expires_at: datetime | None = None,
        trust_ceiling: str | None = None,
    ) -> None:
        self._conn.execute(
            "INSERT INTO api_keys (id, name, secret_hash, role, user_prefix, deny_sensitivity, "
            "access, expires_at, trust_ceiling) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                key_id,
                name,
                secret_hash,
                role,
                user_prefix,
                deny_sensitivity,
                access,
                expires_at,
                trust_ceiling,
            ),
        )

    def revoke(self, key_id: str) -> str | None:
        row = self._conn.execute(
            "UPDATE api_keys SET revoked_at = now() WHERE id = %s AND revoked_at IS NULL "
            "RETURNING name",
            (key_id,),
        ).fetchone()
        return row[0] if row else None

    def find_active(self, key_id: str) -> ActiveKey | None:
        row = self._conn.execute(
            "SELECT name, secret_hash, role, user_prefix, deny_sensitivity, access, "
            "trust_ceiling FROM api_keys WHERE id = %s AND revoked_at IS NULL "
            "AND (expires_at IS NULL OR expires_at > now())",
            (key_id,),
        ).fetchone()
        return ActiveKey(*row) if row else None

    def mark_used(self, key_id: str) -> None:
        self._conn.execute(
            "UPDATE api_keys SET last_used_at = now() WHERE id = %s "
            "AND (last_used_at IS NULL OR last_used_at < now() - interval '1 minute')",
            (key_id,),
        )

    def list_keys(self) -> list[StoredKey]:
        rows = self._conn.execute(
            "SELECT id, name, role, coalesce(user_prefix, '*'), created_at, last_used_at, "
            "revoked_at, deny_sensitivity, access, expires_at, trust_ceiling FROM api_keys "
            "ORDER BY created_at"
        ).fetchall()
        return [StoredKey(*row) for row in rows]

"""Apply the numbered SQL files in memory_layer/migrations to Postgres, each once, in
order. Run with: uv run python -m memory_layer.migrate

- Each file runs in its own transaction, so an upgrade across many versions doesn't
  hold every table's locks until the last file commits.
- Each waits at most lock_timeout for a lock (SET LOCAL lock_timeout) and fails instead
  of queueing behind live traffic, holding up every request queued behind it in turn.
  Run it again when traffic is quieter.
- A file whose first line is "-- memory_layer: no-transaction" runs outside a transaction,
  as one statement (CREATE INDEX CONCURRENTLY can't run in one). If it fails half way,
  fix what it left (an INVALID index) before running again.
- Each applied file's sha256 is recorded. A shipped file that has since changed, or an
  applied migration this code doesn't know (an older memory_layer on a newer database),
  stops the run before anything is applied: the schema isn't what this code expects.
"""

import hashlib
from collections.abc import Iterable
from functools import cache
from importlib import resources
from typing import Any

import psycopg
from psycopg import pq

from memory_layer.storage.base import MigrationError

# Arbitrary constant so two processes starting at once don't both apply a migration.
_MIGRATION_LOCK_ID = 7_412_001
NO_TRANSACTION = "-- memory_layer: no-transaction"

Migration = tuple[str, str]  # (file name, SQL)


@cache
def shipped_migrations() -> tuple[Migration, ...]:
    files = resources.files("memory_layer.migrations").iterdir()
    sql_files = sorted((f for f in files if f.name.endswith(".sql")), key=lambda f: f.name)
    return tuple((f.name, f.read_text()) for f in sql_files)


def checksum(sql: str) -> str:
    """The file's sha256, line endings normalised, so a checkout's line endings don't
    count as a change."""
    return hashlib.sha256(sql.replace("\r\n", "\n").encode()).hexdigest()


def pending_migrations(
    conn: psycopg.Connection[Any], migrations: Iterable[Migration] | None = None
) -> list[str]:
    """The names of the files not applied yet (all of them on an empty database)."""
    migrations = list(shipped_migrations() if migrations is None else migrations)
    if not _has_history(conn):
        return [name for name, _ in migrations]
    applied = {row[0] for row in conn.execute("SELECT name FROM schema_migrations")}
    return [name for name, _ in migrations if name not in applied]


def migrate(
    conn: psycopg.Connection[Any],
    *,
    lock_timeout_seconds: float = 10.0,
    migrations: Iterable[Migration] | None = None,
) -> list[str]:
    """Apply pending migrations, each in its own transaction, and return their names.
    MigrationError, before anything is applied, if the recorded history doesn't match
    the files. lock_timeout_seconds 0 waits for locks as long as it takes."""
    migrations = list(shipped_migrations() if migrations is None else migrations)
    # Our own transactions per file need a connection outside one. A connection already
    # in a transaction (a test's) gets savepoints instead.
    restore_autocommit = None
    if not conn.autocommit and conn.info.transaction_status == pq.TransactionStatus.IDLE:
        restore_autocommit, conn.autocommit = conn.autocommit, True
    conn.execute("SELECT pg_advisory_lock(%s)", (_MIGRATION_LOCK_ID,))
    try:
        _ensure_history(conn)
        applied = _check_history(conn, migrations)
        names = []
        for name, sql in migrations:
            if name not in applied:
                _apply(conn, name, sql, lock_timeout_seconds)
                names.append(name)
        return names
    finally:
        conn.execute("SELECT pg_advisory_unlock(%s)", (_MIGRATION_LOCK_ID,))
        if restore_autocommit is not None:
            conn.autocommit = restore_autocommit


def _has_history(conn: psycopg.Connection[Any]) -> bool:
    row = conn.execute("SELECT to_regclass('schema_migrations') IS NOT NULL").fetchone()
    return bool(row and row[0])


def _ensure_history(conn: psycopg.Connection[Any]) -> None:
    with conn.transaction():
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                name       text PRIMARY KEY,
                applied_at timestamptz NOT NULL DEFAULT now()
            )
            """
        )
        # Recorded from this release on; rows from before get it on their next run.
        conn.execute("ALTER TABLE schema_migrations ADD COLUMN IF NOT EXISTS checksum text")


def _check_history(conn: psycopg.Connection[Any], migrations: list[Migration]) -> set[str]:
    """The applied names, once the recorded history is found to match the files."""
    files = {name: checksum(sql) for name, sql in migrations}
    recorded = dict(conn.execute("SELECT name, checksum FROM schema_migrations").fetchall())
    unknown = sorted(set(recorded) - set(files))
    if unknown:
        raise MigrationError(
            f"the database has migrations this version of memory_layer doesn't know "
            f"({', '.join(unknown)}): it was migrated by a newer version. Run that "
            "version, or restore a backup from before it (docs/operations.md)."
        )
    changed = sorted(n for n, s in recorded.items() if s is not None and s != files[n])
    if changed:
        raise MigrationError(
            f"applied migration files have changed since they ran ({', '.join(changed)}): "
            "shipped migrations must never be edited; add a new numbered file instead."
        )
    unrecorded = [n for n, s in recorded.items() if s is None]
    if unrecorded:  # applied before checksums were kept: record them as they are now
        with conn.transaction():
            for name in unrecorded:
                conn.execute(
                    "UPDATE schema_migrations SET checksum = %s WHERE name = %s",
                    (files[name], name),
                )
    return set(recorded)


def _apply(conn: psycopg.Connection[Any], name: str, sql: str, lock_timeout: float) -> None:
    timeout = f"{int(lock_timeout * 1000)}ms"
    record = "INSERT INTO schema_migrations (name, checksum) VALUES (%s, %s)"
    # Migration files ship with the package: trusted SQL, not built from input.
    if sql.lstrip().startswith(NO_TRANSACTION):
        if conn.info.transaction_status != pq.TransactionStatus.IDLE:
            raise MigrationError(f"{name} must run outside a transaction")
        conn.execute("SELECT set_config('lock_timeout', %s, false)", (timeout,))
        try:
            conn.execute(sql)  # pyright: ignore[reportCallIssue, reportArgumentType]
        finally:
            conn.execute("RESET lock_timeout")
        conn.execute(record, (name, checksum(sql)))
        return
    with conn.transaction():
        conn.execute("SELECT set_config('lock_timeout', %s, true)", (timeout,))
        conn.execute(sql)  # pyright: ignore[reportCallIssue, reportArgumentType]
        conn.execute(record, (name, checksum(sql)))

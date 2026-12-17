import uuid
from contextlib import contextmanager

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from memory_layer import migrate as cli
from memory_layer.config import get_settings
from memory_layer.storage.postgres import PostgresStorage
from memory_layer.storage.postgres.migrate import (
    NO_TRANSACTION,
    MigrationError,
    checksum,
    migrate,
    shipped_migrations,
)


def test_schema_has_expected_tables(conn):
    rows = conn.execute(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'"
    ).fetchall()

    tables = {row[0] for row in rows}
    assert {"memories", "provenance", "audit_log", "schema_migrations"} <= tables


def test_migrate_is_idempotent(conn):
    assert migrate(conn) == []


def test_pgvector_is_installed(conn):
    row = conn.execute("SELECT extversion FROM pg_extension WHERE extname = 'vector'").fetchone()

    assert row is not None


def test_index_tuning_is_applied(conn):
    indexes = {
        row[0]
        for row in conn.execute("SELECT indexname FROM pg_indexes WHERE schemaname = 'public'")
    }
    assert "memories_embedding_idx" not in indexes  # rankings are exact; nothing used it
    assert {"memories_session_status_idx", "turns_session_idx", "memories_expires_idx"} <= indexes
    (options,) = conn.execute(
        "SELECT reloptions FROM pg_class WHERE relname = 'memories'"
    ).fetchone()
    assert "fillfactor=85" in options


def test_readiness_says_ok_once_migrated_and_not_migrated_before(database_url):
    import uuid

    import psycopg
    from psycopg.conninfo import make_conninfo

    from memory_layer.storage.postgres import PostgresStorage

    migrated = PostgresStorage(database_url)
    try:
        assert migrated.readiness() == "ok"
    finally:
        migrated.close()

    name = f"memory_layer_empty_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(database_url, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
        empty = PostgresStorage(make_conninfo(database_url, dbname=name))
        try:
            assert empty.readiness() == "not migrated"
            assert empty.migrate()  # every migration applies to an empty database
            assert empty.readiness() == "ok"
            assert empty.migrate() == []
        finally:
            empty.close()
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


# --- Hardening: per-file transactions, checksums, lock timeouts ---------------------------

SHIPPED = list(shipped_migrations())


def test_every_applied_file_has_its_checksum(conn):
    recorded = dict(conn.execute("SELECT name, checksum FROM schema_migrations").fetchall())
    assert recorded == {name: checksum(sql) for name, sql in SHIPPED}


def test_checksums_missing_from_before_are_filled_in(conn):
    conn.execute("UPDATE schema_migrations SET checksum = NULL WHERE name = %s", (SHIPPED[0][0],))

    assert migrate(conn) == []

    (stored,) = conn.execute(
        "SELECT checksum FROM schema_migrations WHERE name = %s", (SHIPPED[0][0],)
    ).fetchone()
    assert stored == checksum(SHIPPED[0][1])


def test_an_edited_applied_file_stops_the_run_before_anything_is_applied(conn):
    name, sql = SHIPPED[3]
    edited = [*SHIPPED[:3], (name, sql + "\n-- edited"), *SHIPPED[4:]]
    edited.append(("9999_new.sql", "CREATE TABLE zz_never (id int)"))

    with pytest.raises(MigrationError, match=name):
        migrate(conn, migrations=edited)
    assert conn.execute("SELECT to_regclass('zz_never')").fetchone() == (None,)


def test_an_older_version_refuses_a_database_a_newer_one_migrated(conn):
    with pytest.raises(MigrationError, match="newer version"):
        migrate(conn, migrations=SHIPPED[:-1])


def test_each_file_is_its_own_transaction(conn):
    later = [("9998_ok.sql", "CREATE TABLE zz_ok (id int)"), ("9999_bad.sql", "SELECT 1/0")]

    with pytest.raises(psycopg.errors.DivisionByZero):
        migrate(conn, migrations=[*SHIPPED, *later])

    # The first new file stays applied; only the failing one rolled back.
    assert conn.execute("SELECT to_regclass('zz_ok')").fetchone() != (None,)
    names = {row[0] for row in conn.execute("SELECT name FROM schema_migrations")}
    assert "9998_ok.sql" in names and "9999_bad.sql" not in names


@contextmanager
def scratch_database(database_url):
    """A migrated database of its own, for what a test's rolled-back transaction can't
    show: other connections' locks, statements that can't run in a transaction."""
    name = f"memory_layer_scratch_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(database_url, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
        url = make_conninfo(database_url, dbname=name)
        try:
            storage = PostgresStorage(url)
            storage.migrate()
            storage.close()
            yield url
        finally:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def test_a_migration_waits_only_so_long_for_a_lock(database_url):
    with (
        scratch_database(database_url) as url,
        psycopg.connect(url) as holder,
        psycopg.connect(url) as migrator,
    ):
        holder.execute("LOCK TABLE memories IN ACCESS SHARE MODE")  # a long read, say
        slow = ("9999_alter.sql", "ALTER TABLE memories ADD COLUMN zz int")

        with pytest.raises(psycopg.errors.LockNotAvailable):
            migrate(migrator, lock_timeout_seconds=0.2, migrations=[*SHIPPED, slow])

        holder.rollback()
        assert migrate(migrator, lock_timeout_seconds=0.2, migrations=[*SHIPPED, slow]) == [
            "9999_alter.sql"
        ]


def test_a_no_transaction_file_can_build_an_index_concurrently(database_url):
    concurrent = (
        "9999_index.sql",
        f"{NO_TRANSACTION}\nCREATE INDEX CONCURRENTLY zz_turns_role_idx ON turns (role)",
    )
    with scratch_database(database_url) as url, psycopg.connect(url) as conn:
        assert migrate(conn, migrations=[*SHIPPED, concurrent]) == ["9999_index.sql"]
        assert conn.execute("SELECT to_regclass('zz_turns_role_idx')").fetchone() != (None,)


def test_readiness_waits_for_pending_migrations(database_url):
    with scratch_database(database_url) as url:
        storage = PostgresStorage(url)
        try:
            assert storage.readiness() == "ok"
            with psycopg.connect(url, autocommit=True) as conn:
                conn.execute("DELETE FROM schema_migrations WHERE name = %s", (SHIPPED[-1][0],))
            assert storage.readiness() == "not migrated"
            assert storage.pending_migrations() == [SHIPPED[-1][0]]
        finally:
            storage.close()


def test_the_command_checks_and_can_be_turned_off(database_url, monkeypatch, capsys):
    monkeypatch.setenv("MEMORY_LAYER_DATABASE_URL", database_url)
    get_settings.cache_clear()
    assert cli.main(["--check"]) == 0
    assert "0 pending" in capsys.readouterr().out

    monkeypatch.setenv("MEMORY_LAYER_AUTO_MIGRATE", "false")
    get_settings.cache_clear()
    monkeypatch.setattr(cli, "open_storage", lambda _: pytest.fail("touched the database"))
    assert cli.main(["--if-enabled"]) == 0
    assert "not migrating" in capsys.readouterr().out

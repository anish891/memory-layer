"""Fixtures for tests that need a real Postgres with pgvector.

Each test session creates a throwaway database, migrates it, and drops it afterwards.
Each test runs inside a transaction that is rolled back, so tests can't see each other.

Set TEST_DATABASE_URL to point somewhere other than the docker compose Postgres.
These tests are skipped when Postgres is unreachable, unless REQUIRE_DB=1 (as in CI).
"""

import os
import uuid

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from memory_layer.storage.postgres import PostgresSession, configure_connection
from memory_layer.storage.postgres.migrate import migrate

DEFAULT_URL = "postgresql://memory_layer:memory_layer@localhost:5433/memory_layer"


@pytest.fixture(scope="session")
def database_url():
    admin_url = os.environ.get("TEST_DATABASE_URL", DEFAULT_URL)
    try:
        admin = psycopg.connect(admin_url, autocommit=True, connect_timeout=3)
    except psycopg.OperationalError as exc:
        if os.environ.get("REQUIRE_DB") == "1":
            raise
        pytest.skip(f"Postgres not reachable ({exc.__class__.__name__}); start docker compose")

    name = f"memory_layer_test_{uuid.uuid4().hex[:8]}"
    admin.execute(f'CREATE DATABASE "{name}"')
    url = make_conninfo(admin_url, dbname=name)
    try:
        with psycopg.connect(url) as conn:
            migrate(conn)
        yield url
    finally:
        admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        admin.close()


@pytest.fixture
def fresh_database(database_url):
    """A migrated database of the test's own, for a test that commits: other tests
    count the shared database's rows (the audit log above all)."""
    name = f"memory_layer_fresh_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(make_conninfo(database_url, dbname="postgres"), autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
        url = make_conninfo(database_url, dbname=name)
        try:
            with psycopg.connect(url) as conn:
                migrate(conn)
            yield url
        finally:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


@pytest.fixture
def conn(database_url):
    with (
        psycopg.connect(database_url, autocommit=True) as conn,
        conn.transaction(force_rollback=True),
    ):
        configure_connection(conn)
        yield conn


@pytest.fixture
def session(conn):
    """A storage session on the test's connection: same transaction, rolled back."""
    return PostgresSession(conn)

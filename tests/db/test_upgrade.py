"""Upgrading a database a release filled (QA-004): every migration since applies to
real data, and the audit chain, search, history, export and forget still work.

tests/fixtures/upgrade/v0.10.0.sql is v0.10.0's own database, filled by that release's
code (see make_fixture.py there). When a release ships migrations that change data,
add a fixture for it the same way."""

import uuid
from pathlib import Path

import psycopg
import pytest
from fakes import HashingEmbedder
from psycopg.conninfo import make_conninfo

from memory_layer.audit.log import entries_for_user, verify_log
from memory_layer.config import Settings
from memory_layer.memory.export import export_user
from memory_layer.memory.forget import forget_user
from memory_layer.memory.graph import NoGraph
from memory_layer.memory.inspect import explain, history
from memory_layer.memory.models import Scope
from memory_layer.memory.search import MemorySearcher
from memory_layer.storage.postgres import PostgresSession, PostgresStorage, configure_connection
from memory_layer.storage.postgres.migrate import checksum, shipped_migrations

FIXTURES = Path(__file__).parent.parent / "fixtures" / "upgrade"
ASHA = Scope(user_id="acme:asha")
V0_10_0_MIGRATIONS = 29


@pytest.fixture
def upgraded(database_url):
    """A database loaded from v0.10.0's dump, then migrated by today's code."""
    name = f"memory_layer_upgrade_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(database_url, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
        url = make_conninfo(database_url, dbname=name)
        try:
            with psycopg.connect(url, autocommit=True) as conn:
                conn.execute((FIXTURES / "v0.10.0.sql").read_text())
            storage = PostgresStorage(url)
            applied = storage.migrate()
            yield storage, url, applied
            storage.close()
        finally:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


@pytest.fixture
def session(upgraded):
    _, url, _ = upgraded
    with psycopg.connect(url, autocommit=True) as conn:
        configure_connection(conn)
        yield PostgresSession(conn)


def test_every_later_migration_applies_to_a_filled_database(upgraded):
    storage, url, applied = upgraded
    shipped = list(shipped_migrations())

    assert applied == [name for name, _ in shipped[V0_10_0_MIGRATIONS:]]
    assert storage.readiness() == "ok"
    with psycopg.connect(url) as conn:
        recorded = dict(conn.execute("SELECT name, checksum FROM schema_migrations"))
    # Files a release shipped are never edited: their checksums still match.
    assert recorded == {name: checksum(sql) for name, sql in shipped}


def test_the_audit_chain_written_before_still_verifies(session):
    report = verify_log(session)

    assert report.ok, report
    assert report.entries_checked > 20


def test_what_was_stored_is_still_found_and_explained(session):
    (mumbai_id,) = session.conn.execute(
        "SELECT id FROM memories WHERE text = 'User lives in Mumbai.'"
    ).fetchone()
    # Before any new search: the ranking comes from v0.10.0's ACCESS entries (one per
    # memory, from before migration 0034 grouped them by search).
    why = explain(session, mumbai_id)
    assert why is not None and why.sources and why.last_ranking is not None
    assert why.previous_version is not None
    assert why.previous_version.text == "User lives in Pune."

    searcher = MemorySearcher(HashingEmbedder(), NoGraph(), Settings(_env_file=None))
    hits = searcher.search(session, "where does the user live", ASHA, actor="t", k=3).hits

    assert hits[0].memory.id == mumbai_id
    lineage = history(session, mumbai_id)
    assert lineage is not None
    assert [v.text for v in lineage.versions] == ["User lives in Pune.", "User lives in Mumbai."]


def test_export_and_forget_reach_every_row_the_release_wrote(session):
    rows = list(export_user(session, "acme:asha", actor="t", reason="test"))
    kinds = {row["type"] for row in rows}
    assert {"memory", "turn", "document", "import", "connector", "end"} <= kinds

    forget_user(session, "acme:asha", reason="upgrade test", actor="t")

    conn = session.conn
    left = conn.execute(
        "SELECT count(*) FROM memories WHERE user_id = 'acme:asha' AND text IS NOT NULL"
    ).fetchone()
    assert left == (0,)
    spoken = conn.execute(
        "SELECT count(*) FROM turns WHERE user_id = 'acme:asha' AND content IS NOT NULL"
    ).fetchone()
    assert spoken == (0,)
    assert verify_log(session).ok
    assert entries_for_user(session, "acme:asha", action="FORGET")


def test_a_user_forgotten_before_the_upgrade_stays_forgotten(session):
    conn = session.conn
    assert conn.execute(
        "SELECT count(*) FROM memories WHERE user_id = 'acme:ravi' AND text IS NOT NULL"
    ).fetchone() == (0,)
    assert conn.execute(
        "SELECT count(*) FROM turns WHERE user_id = 'acme:ravi' AND content IS NOT NULL"
    ).fetchone() == (0,)
    # v0.10.0 kept when each forgotten message was sent; migration 0037 clears it.
    assert conn.execute(
        "SELECT count(*), count(said_at) FROM turns WHERE user_id = 'acme:ravi'"
    ).fetchone() == (2, 0)

"""The operator commands as entry points (QA-006): what `python -m memory_layer.<name>`
runs, against a database of their own, reading settings from the environment the way
a cron job or a container does."""

import sys
import uuid
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from seeding import seed
from test_graph_neo4j import PASSWORD, URL, driver  # noqa: F401  (fixture)

from memory_layer import expire, graph_rebuild, migrate, screen
from memory_layer.config import get_settings
from memory_layer.memory.graph import Neo4jGraph
from memory_layer.memory.models import Scope
from memory_layer.storage.postgres import configure_connection


@pytest.fixture
def env(fresh_database, monkeypatch):
    monkeypatch.setenv("MEMORY_LAYER_DATABASE_URL", fresh_database)
    get_settings.cache_clear()
    yield fresh_database
    get_settings.cache_clear()


def test_migrate_check_and_apply_report_and_exit_codes(env, capsys):
    assert migrate.main(["--check"]) == 0
    assert "0 pending migration(s): none" in capsys.readouterr().out
    assert migrate.main([]) == 0
    assert "applied 0 migration(s): none" in capsys.readouterr().out


def test_migrate_if_enabled_does_nothing_when_turned_off(env, capsys, monkeypatch):
    monkeypatch.setenv("MEMORY_LAYER_AUTO_MIGRATE", "false")
    get_settings.cache_clear()
    assert migrate.main(["--if-enabled"]) == 0
    assert "not migrating" in capsys.readouterr().out


def test_expire_erases_what_has_expired_and_says_so(env, capsys, monkeypatch):
    monkeypatch.setenv("MEMORY_LAYER_GRAPH_ENABLED", "false")
    get_settings.cache_clear()
    with psycopg.connect(env, autocommit=True) as conn:
        configure_connection(conn)
        gone = seed(conn, "A code that expired.", scope=Scope(user_id="acme:asha"))
        conn.execute(
            "UPDATE memories SET expires_at = %s WHERE id = %s",
            (datetime.now(UTC) - timedelta(days=1), gone),
        )

    expire.main()

    out = capsys.readouterr().out
    assert out.strip(), "prints a summary"
    with psycopg.connect(env) as conn:
        row = conn.execute("SELECT text FROM memories WHERE id = %s", (gone,)).fetchone()
        assert row is not None
        text = row[0]
        actions = [r[0] for r in conn.execute("SELECT action FROM audit_log")]
    assert text != "A code that expired." and "EXPIRE" in actions


def test_screen_dry_run_reports_and_changes_nothing(env, capsys, monkeypatch):
    card = "4111 1111 1111 1111"
    with psycopg.connect(env, autocommit=True) as conn:
        configure_connection(conn)
        seed(conn, f"Asha's card is {card}.", scope=Scope(user_id="acme:asha"))
    monkeypatch.setattr(sys, "argv", ["screen", "--rescan", "--dry-run"])

    screen.main()

    out = capsys.readouterr().out
    assert "1 users screened; would change: 1 memories" in out
    with psycopg.connect(env) as conn:
        [(text,)] = conn.execute("SELECT text FROM memories").fetchall()
    assert card in text, "a dry run changes nothing"


def test_graph_rebuild_fills_the_configured_namespace(env, capsys, monkeypatch, driver):  # noqa: F811
    namespace = f"cli-{uuid.uuid4().hex[:8]}"
    monkeypatch.setenv("MEMORY_LAYER_NEO4J_URL", URL)
    monkeypatch.setenv("MEMORY_LAYER_NEO4J_PASSWORD", PASSWORD)
    monkeypatch.setenv("MEMORY_LAYER_GRAPH_NAMESPACE", namespace)
    get_settings.cache_clear()
    with psycopg.connect(env, autocommit=True) as conn:
        configure_connection(conn)
        seed(conn, "Asha works at Acme.", scope=Scope(user_id="acme:asha"))

    try:
        graph_rebuild.main()
    finally:
        Neo4jGraph(URL, "neo4j", PASSWORD, namespace, driver=driver).clear_namespace()

    assert f"graph namespace '{namespace}' rebuilt from 1 memories" in capsys.readouterr().out

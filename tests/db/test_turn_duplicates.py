"""Two adds of the same message at once store one turn (BE-010, migrations 0041-0042)."""

import threading
import uuid
from pathlib import Path

import psycopg
from fakes import HashingEmbedder

from memory_layer.memory.models import Message, Scope
from memory_layer.storage.postgres import PostgresSession, configure_connection

MIGRATIONS = Path(__file__).parents[2] / "src/memory_layer/migrations"
_embed = HashingEmbedder()


def keep(conn, scope, text="I moved to Pune."):
    PostgresSession(conn).turns.insert_turns(
        scope, [Message(id="m1", role="user", content=text)], _embed.embed([text])
    )


def test_a_second_add_racing_the_first_stores_nothing(database_url):
    scope = Scope(user_id=f"race-{uuid.uuid4().hex[:8]}")
    first = psycopg.connect(database_url)
    second = psycopg.connect(database_url)
    try:
        for c in (first, second):
            configure_connection(c)
        keep(first, scope)  # stored, not committed yet: the second add can't see it

        racer = threading.Thread(target=lambda: (keep(second, scope), second.commit()))
        racer.start()
        racer.join(timeout=0.5)
        assert racer.is_alive()  # waiting on the unique index, not inserting a copy
        first.commit()
        racer.join(timeout=10)
        assert not racer.is_alive()

        with psycopg.connect(database_url) as check:
            stored = check.execute(
                "SELECT count(*) FROM turns WHERE user_id = %s", (scope.user_id,)
            ).fetchone()
        assert stored == (1,)
    finally:
        with psycopg.connect(database_url, autocommit=True) as tidy:
            tidy.execute("DELETE FROM turns WHERE user_id = %s", (scope.user_id,))
        first.close()
        second.close()


def test_the_migration_removes_duplicates_already_stored(conn):
    conn.execute("DROP INDEX turns_one_per_message_idx")  # as before 0042
    scope = Scope(user_id="asha")
    keep(conn, scope)
    PostgresSession(conn).conn.execute(
        "INSERT INTO turns (user_id, message_id, role, content) "
        "SELECT user_id, message_id, role, content FROM turns WHERE user_id = 'asha'"
    )
    keep(conn, scope, "Something else.")  # same id, other text: not a duplicate
    assert conn.execute("SELECT count(*) FROM turns").fetchone() == (3,)

    conn.execute((MIGRATIONS / "0041_turn_duplicates.sql").read_text())

    left = conn.execute("SELECT content FROM turns ORDER BY seq").fetchall()
    assert left == [("I moved to Pune.",), ("Something else.",)]

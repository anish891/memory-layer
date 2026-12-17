"""Call-start prefetch: the right memories, in the right lists, quickly."""

import statistics
from datetime import date

import pytest
from fakes import HashingEmbedder, use_connection
from fastapi.testclient import TestClient

from memory_layer.config import get_settings
from memory_layer.main import create_app
from memory_layer.memory.models import Scope
from memory_layer.memory.prefetch import LIMITS, prefetch
from memory_layer.storage.postgres import PostgresSession

CALLER = Scope(user_id="caller-1")
_embed = HashingEmbedder()


def put(conn, text, *, scope=CALLER, kind="fact", status="active", due=None, age_minutes=0):
    session = PostgresSession(conn)
    memory_id = session.memories.insert_memory(
        scope=scope,
        text=text,
        entities=[],
        embedding=_embed.embed([text])[0],
        confidence=0.9,
        status=status,
        kind=kind,
        due_date=due,
        owed_by="agent" if kind == "commitment" else None,
    )
    if age_minutes:
        conn.execute(
            "UPDATE memories SET created_at = now() - make_interval(mins => %s) WHERE id = %s",
            (age_minutes, memory_id),
        )
    return memory_id


def texts(items):
    return [item.text for item in items]


def test_memories_land_in_the_right_lists(conn, session):
    put(conn, "Agent will call back.", kind="commitment", due=date(2024, 3, 16))
    put(conn, "AC is broken.", kind="complaint")
    closed = put(conn, "Order arrived late.", kind="complaint")
    session.memories.close_item(closed, note=None)
    put(conn, "User lives in Andheri.", status="unconfirmed")
    put(conn, "User prefers email.")
    put(conn, "User lived in Pune.", status="superseded")
    put(conn, "Someone else's fact.", scope=Scope(user_id="caller-2"))

    result = prefetch(session, "caller-1", actor="test")

    assert texts(result.open_commitments) == ["Agent will call back."]
    assert texts(result.open_complaints) == ["AC is broken."]
    assert texts(result.to_confirm) == ["User lives in Andheri."]
    assert texts(result.recent_facts) == ["User prefers email."]


def test_commitments_come_soonest_due_first(conn, session):
    put(conn, "No date.", kind="commitment")
    put(conn, "Due later.", kind="commitment", due=date(2024, 4, 1))
    put(conn, "Due sooner.", kind="commitment", due=date(2024, 3, 20))

    assert texts(prefetch(session, "caller-1", actor="t").open_commitments) == [
        "Due sooner.",
        "Due later.",
        "No date.",
    ]


def test_only_the_newest_facts_are_returned(conn, session):
    for minutes in range(12, 0, -1):
        put(conn, f"Fact from {minutes} minutes ago.", age_minutes=minutes)

    facts = texts(prefetch(session, "caller-1", actor="t").recent_facts)

    assert len(facts) == LIMITS["fact"] == 10
    assert facts[0] == "Fact from 1 minutes ago."
    assert "Fact from 12 minutes ago." not in facts


def test_one_audit_entry_lists_what_was_shown_without_text(conn, session):
    ids = {put(conn, "AC is broken.", kind="complaint"), put(conn, "User prefers email.")}

    prefetch(session, "caller-1", actor="t")

    [(action, payload)] = conn.execute("SELECT action, payload_json FROM audit_log").fetchall()
    assert action == "ACCESS"
    assert {str(i) for i in ids} == set(payload["memory_ids"])
    assert "AC" not in str(payload)


def test_prefetch_does_not_count_as_recent_use(conn, session):
    memory_id = put(conn, "User prefers email.")

    prefetch(session, "caller-1", actor="t")

    memory = session.memories.get_memory(memory_id)
    assert (memory.last_accessed_at, memory.access_count) == (None, 0)


def test_unknown_caller_gets_empty_lists_and_no_audit_entry(conn, session):
    result = prefetch(session, "nobody", actor="t")

    assert result.open_commitments == result.recent_facts == []
    assert conn.execute("SELECT count(*) FROM audit_log").fetchone()[0] == 0


def test_stays_well_under_budget_for_a_long_history(conn, session):
    # A caller with 2,000 memories; the call-start budget is 150 ms end to end.
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO memories (user_id, text, embedding, confidence, kind, item_state)"
            " VALUES (%s, %s, %s, 0.9, %s, %s)",
            [
                (
                    "caller-1",
                    f"Memory {i}.",
                    _embed.embed([f"Memory {i}."])[0],
                    "complaint" if i % 50 == 0 else "fact",
                    "open" if i % 50 == 0 else None,
                )
                for i in range(2000)
            ],
        )

    timings = [prefetch(session, "caller-1", actor="t").took_ms for _ in range(7)]

    assert statistics.median(timings) < 50


# --- HTTP -----------------------------------------------------------------------------


@pytest.fixture
def client(conn, monkeypatch):
    monkeypatch.setenv("MEMORY_LAYER_PHONE_HASH_KEY", "test-key")
    get_settings.cache_clear()
    app = create_app()
    use_connection(app, conn)
    return TestClient(app)


def test_prefetch_by_user_id(client, conn):
    put(conn, "User prefers email.")

    body = client.get("/scopes/caller-1/prefetch").json()

    assert [f["text"] for f in body["recent_facts"]] == ["User prefers email."]

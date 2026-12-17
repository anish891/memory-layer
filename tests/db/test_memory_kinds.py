"""Commitments and complaints: extraction, closing, search filters, forgetting."""

from datetime import date

import psycopg
import pytest
from fakes import HashingEmbedder, ScriptedLLM, use_connection
from fastapi.testclient import TestClient

from memory_layer.config import Settings
from memory_layer.main import create_app
from memory_layer.memory.forget import forget_user
from memory_layer.memory.graph import NoGraph
from memory_layer.memory.items import NotAnOpenItem, close_item
from memory_layer.memory.models import (
    Classification,
    ExtractedFact,
    Extraction,
    Message,
    Relation,
    Scope,
)
from memory_layer.memory.search import MemorySearcher
from memory_layer.memory.write import MemoryWriter
from memory_layer.routes.memories import get_embedder
from memory_layer.storage.postgres import PostgresSession

CALLER = Scope(user_id="caller-1")


@pytest.fixture
def llm():
    return ScriptedLLM()


@pytest.fixture
def writer(llm):
    return MemoryWriter(llm, HashingEmbedder(), Settings(_env_file=None))


def remember(conn, writer, llm, *facts):
    """facts: ExtractedFact kwargs; each gets its own message."""
    session = PostgresSession(conn)
    extracted, messages = [], []
    for i, fact in enumerate(facts):
        extracted.append(ExtractedFact(confidence=0.9, source_message_id=f"m{i}", **fact))
        messages.append(Message(id=f"m{i}", role="user", content=fact["text"]))
    llm.queue(Extraction(facts=extracted))
    # Later facts are compared with earlier ones; script them all as unrelated.
    for _ in facts[1:]:
        llm.queue(Classification(relation=Relation.NEW, reason="unrelated"))
    return writer.add(session, messages, CALLER, actor="test").changes


def commitment(text="Agent promised to call the user back on 9 May 2023."):
    return {"text": text, "kind": "commitment", "owed_by": "agent", "due_date": date(2023, 5, 9)}


def complaint(text="User's order arrived broken."):
    return {"text": text, "kind": "complaint"}


def test_kinds_are_stored_with_their_lifecycle(conn, writer, llm, session):
    changes = remember(
        conn, writer, llm, commitment(), complaint(), {"text": "User lives in Pune."}
    )

    assert [c.kind for c in changes] == ["commitment", "complaint", "fact"]
    promise, broken, fact = (session.memories.get_memory(c.memory_id) for c in changes)
    assert (promise.item_state, promise.owed_by, promise.due_date) == (
        "open",
        "agent",
        date(2023, 5, 9),
    )
    assert (broken.item_state, broken.owed_by) == ("open", None)
    assert fact.item_state is None


def test_owed_by_and_due_date_are_ignored_on_non_commitments(conn, writer, llm, session):
    [change] = remember(
        conn, writer, llm, {**complaint(), "owed_by": "agent", "due_date": date(2023, 5, 9)}
    )

    memory = session.memories.get_memory(change.memory_id)
    assert (memory.owed_by, memory.due_date) == (None, None)


def test_closing_an_item_records_when_and_audits_without_the_note(conn, writer, llm, session):
    [change] = remember(conn, writer, llm, complaint())

    closed = close_item(
        session, change.memory_id, note="Refund of 1200 sent to Priya", actor="test"
    )

    assert closed.item_state == "closed"
    assert closed.closed_at is not None
    assert closed.closed_note == "Refund of 1200 sent to Priya"
    payload = conn.execute(
        "SELECT payload_json::text FROM audit_log WHERE action = 'UPDATE'"
    ).fetchone()[0]
    assert "Priya" not in payload


def test_facts_and_closed_items_cannot_be_closed(conn, writer, llm, session):
    fact, item = remember(conn, writer, llm, {"text": "User lives in Pune."}, complaint())
    close_item(session, item.memory_id, note=None, actor="test")

    for memory_id in (fact.memory_id, item.memory_id):
        with pytest.raises(NotAnOpenItem):
            close_item(session, memory_id, note=None, actor="test")


def test_search_can_ask_for_open_items_only(conn, writer, llm, session):
    open_one, closed_one, _fact = remember(
        conn,
        writer,
        llm,
        commitment("Agent will send the invoice."),
        complaint("User's invoice was wrong."),
        {"text": "User pays invoices by card."},
    )
    close_item(session, closed_one.memory_id, note=None, actor="test")
    searcher = MemorySearcher(HashingEmbedder(), NoGraph(), Settings(_env_file=None))

    everything = searcher.search(session, "invoice", CALLER, actor="test").hits
    still_open = searcher.search(
        session, "invoice", CALLER, open_items_only=True, actor="test"
    ).hits
    complaints = searcher.search(session, "invoice", CALLER, kinds=["complaint"], actor="test").hits

    assert len(everything) == 3
    assert [h.memory.id for h in still_open] == [open_one.memory_id]
    assert [h.memory.id for h in complaints] == [closed_one.memory_id]


def test_forget_erases_who_owed_what_and_closing_notes(conn, writer, llm, session):
    promise, gripe = remember(conn, writer, llm, commitment(), complaint())
    close_item(session, gripe.memory_id, note="Sent a replacement to Priya", actor="test")

    forget_user(session, "caller-1", reason="ticket 9", actor="test")

    for change in (promise, gripe):
        memory = session.memories.get_memory(change.memory_id)
        assert (memory.owed_by, memory.closed_note, memory.text) == (None, None, None)


def test_database_refuses_a_closed_item_without_a_closing_time(conn, session):
    item_id = session.memories.insert_memory(
        scope=CALLER,
        text="User's order arrived broken.",
        entities=[],
        embedding=HashingEmbedder().embed(["broken"])[0],
        confidence=0.9,
        kind="complaint",
    )

    with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
        conn.execute("UPDATE memories SET item_state = 'closed' WHERE id = %s", (item_id,))


# --- HTTP ----------------------------------------------------------------------------


@pytest.fixture
def client(conn):
    app = create_app()
    use_connection(app, conn)
    app.dependency_overrides[get_embedder] = HashingEmbedder
    return TestClient(app)


def test_close_endpoint(client, conn, writer, llm):
    [change] = remember(conn, writer, llm, complaint())

    first = client.post(f"/memories/{change.memory_id}/close", json={"note": "refunded"})
    again = client.post(f"/memories/{change.memory_id}/close", json={})
    missing = client.post("/memories/00000000-0000-0000-0000-000000000000/close", json={})

    assert first.status_code == 200
    assert first.json()["item_state"] == "closed"
    assert again.status_code == 409
    assert missing.status_code == 404


def test_search_endpoint_filters(client, conn, writer, llm):
    remember(
        conn,
        writer,
        llm,
        commitment("Agent will send the invoice."),
        {"text": "User pays invoices by card."},
    )

    body = client.post(
        "/memories/search",
        json={
            "user_id": "caller-1",
            "query": "invoice",
            "open_items_only": True,
        },
    ).json()

    assert [h["memory"]["kind"] for h in body["hits"]] == ["commitment"]

"""Conversation turns: kept on add, searchable next to memories, erased by forget."""

import psycopg
import pytest
from fakes import HashingEmbedder, ScriptedLLM, use_connection
from fastapi.testclient import TestClient
from seeding import ASHA

from memory_layer.audit.chain import AuditAction
from memory_layer.audit.log import iter_entries
from memory_layer.config import Settings
from memory_layer.main import create_app
from memory_layer.memory.forget import forget_user
from memory_layer.memory.graph import NoGraph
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

BRUNO = "I spent the weekend painting a sunset for my sister's birthday."


@pytest.fixture
def llm():
    return ScriptedLLM()


def make_writer(llm, **settings):
    return MemoryWriter(llm, HashingEmbedder(), Settings(_env_file=None, **settings))


@pytest.fixture
def searcher():
    return MemorySearcher(HashingEmbedder(), NoGraph(), Settings(_env_file=None))


def chat(conn, writer, llm, *, scope=ASHA, text=BRUNO, msg="m1"):
    # Extraction keeps one plain fact; the episode itself survives only as a turn.
    session = PostgresSession(conn)
    llm.queue(
        Extraction(
            facts=[ExtractedFact(text="User has a sister.", confidence=0.9, source_message_id=msg)]
        )
    )
    messages = [Message(id=msg, role="user", content=text, timestamp="8 May 2023")]
    return writer.add(session, messages, scope, actor="test")


def stored_turns(conn):
    return conn.execute("SELECT user_id, message_id, role, content, said_at FROM turns").fetchall()


def test_add_keeps_the_turns(conn, llm):
    chat(conn, make_writer(llm), llm)

    assert stored_turns(conn) == [("asha", "m1", "user", BRUNO, "8 May 2023")]


def test_turns_can_be_switched_off(conn, llm):
    chat(conn, make_writer(llm, keep_turns=False), llm)

    assert stored_turns(conn) == []


def test_search_returns_turns_only_when_asked(conn, llm, searcher, session):
    chat(conn, make_writer(llm), llm)

    plain = searcher.search(session, "painting a sunset", ASHA, actor="test")
    with_turns = searcher.search(session, "painting a sunset", ASHA, actor="test", turns_k=3)

    assert plain.turns == []
    assert [t.turn.content for t in with_turns.turns] == [BRUNO]
    assert with_turns.turns[0].rank == 1


def test_turns_stay_in_their_scope(conn, llm, searcher, session):
    writer = make_writer(llm)
    chat(conn, writer, llm)
    chat(conn, writer, llm, scope=Scope(user_id="ravi"), text="I painted my fence.", msg="r1")

    result = searcher.search(session, "painting", ASHA, actor="test", turns_k=10)

    assert [t.turn.user_id for t in result.turns] == ["asha"]


def test_a_user_prefix_limits_the_turns(conn, llm, searcher, session):
    writer = make_writer(llm)
    chat(conn, writer, llm, scope=Scope(user_id="caller_1", agent_id="bot"))
    chat(conn, writer, llm, scope=Scope(user_id="staff_1", agent_id="bot"), msg="s1")

    result = searcher.search(
        session, "painting", Scope(agent_id="bot"), actor="test", turns_k=10, user_prefix="caller_"
    )

    assert [t.turn.user_id for t in result.turns] == ["caller_1"]


def test_a_listing_returns_no_turns(conn, llm, searcher, session):
    chat(conn, make_writer(llm), llm)

    assert searcher.search(session, None, ASHA, actor="test", turns_k=5).turns == []


def test_returned_turns_are_audited_without_their_text(conn, llm, searcher, session):
    chat(conn, make_writer(llm), llm)

    result = searcher.search(session, "painting a sunset", ASHA, actor="test", turns_k=3)

    entry = [e for e in iter_entries(session) if e.reason == "turns returned by search"][-1]
    assert entry.action == AuditAction.ACCESS
    assert entry.payload == {"turn_ids": [str(result.turns[0].turn.id)]}
    assert "sunset" not in str(entry.payload)


def test_forget_erases_the_users_turns(conn, llm, searcher, session):
    writer = make_writer(llm)
    chat(conn, writer, llm)
    chat(conn, writer, llm, scope=Scope(user_id="ravi"), text="I painted my fence.", msg="r1")

    receipt = forget_user(session, "asha", actor="test", reason="user asked")

    assert receipt.turns_forgotten == 1
    # Content, role (which can be a speaker's name) and when it was said are gone;
    # only the ids stay.
    assert ("asha", "m1", "forgotten", None, None) in stored_turns(conn)
    assert ("ravi", "r1", "user", "I painted my fence.", "8 May 2023") in stored_turns(conn)
    assert searcher.search(session, "painting", ASHA, actor="test", turns_k=5).turns == []
    assert searcher.search(
        session, "painting", Scope(user_id="ravi"), actor="test", turns_k=5
    ).turns


def test_the_database_refuses_a_forgotten_turn_with_text(conn, llm):
    chat(conn, make_writer(llm), llm)

    with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
        conn.execute("UPDATE turns SET forgotten_at = now(), embedding = NULL")


def test_the_search_api_takes_turns_k(conn, llm):
    chat(conn, make_writer(llm), llm)
    app = create_app()
    use_connection(app, conn)
    app.dependency_overrides[get_embedder] = HashingEmbedder
    client = TestClient(app)

    response = client.post(
        "/memories/search", json={"user_id": "asha", "query": "painting", "turns_k": 2}
    )

    assert response.status_code == 200
    assert response.json()["turns"][0]["turn"]["content"] == BRUNO


def resend(conn, writer, llm, first_id, **kwargs):
    # The fact extracted again matches the first one, so it's classified DUPLICATE.
    llm.queue(Classification(relation=Relation.DUPLICATE, target_memory_id=first_id, reason="same"))
    return chat(conn, writer, llm, **kwargs)


def test_sending_the_same_messages_again_keeps_one_copy(conn, llm, session):
    writer = make_writer(llm)
    first = chat(conn, writer, llm).changes[0].memory_id
    confidence = session.memories.get_memory(first).confidence

    again = resend(conn, writer, llm, first).changes[0]

    assert len(stored_turns(conn)) == 1
    assert again.memory_id == first
    # A retried add isn't a second witness: confidence stays where it was.
    assert session.memories.get_memory(first).confidence == confidence
    assert len(session.memories.sources_for(first)) == 1


def test_a_reused_message_id_with_new_text_is_kept(conn, llm):
    writer = make_writer(llm)
    first = chat(conn, writer, llm).changes[0].memory_id

    resend(conn, writer, llm, first, text="My sister is visiting next week.")

    assert [row[3] for row in stored_turns(conn)] == [BRUNO, "My sister is visiting next week."]


def test_the_same_message_for_another_user_is_kept(conn, llm):
    writer = make_writer(llm)
    chat(conn, writer, llm)

    chat(conn, writer, llm, scope=Scope(user_id="ravi"))

    assert sorted(row[0] for row in stored_turns(conn)) == ["asha", "ravi"]


def test_the_same_message_in_another_session_is_kept_and_retries_are_not(conn, llm):
    writer = make_writer(llm)
    call_1 = Scope(user_id="asha", session_id="call-1")
    first = chat(conn, writer, llm, scope=call_1).changes[0].memory_id
    resend(conn, writer, llm, first, scope=call_1)

    resend(conn, writer, llm, first, scope=Scope(user_id="asha", session_id="call-2"))

    assert len(stored_turns(conn)) == 2

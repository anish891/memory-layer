"""Gating: facts from an untrusted source wait for confirmation, and never override
what is believed until confirmed."""

import pytest
from fakes import FakeGraph, HashingEmbedder, ScriptedLLM, use_connection
from fastapi.testclient import TestClient

from memory_layer.config import Settings
from memory_layer.main import create_app
from memory_layer.memory import gating
from memory_layer.memory.forget import forget_user
from memory_layer.memory.graph import NoGraph
from memory_layer.memory.inspect import explain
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
from memory_layer.routes.memories import get_embedder, get_graph
from memory_layer.storage.postgres import PostgresSession

CALLER = Scope(user_id="caller-1")
# Who the message came from: the person (believed) or a document or tool output
# (held unconfirmed, MEMORY_LAYER_EXTERNAL_FACT_STATUS's default).
CLEAR, MUMBLED = "user", "external"


@pytest.fixture
def llm():
    return ScriptedLLM()


@pytest.fixture
def graph():
    return FakeGraph()


@pytest.fixture
def writer(llm, graph):
    return MemoryWriter(llm, HashingEmbedder(), Settings(_env_file=None), graph=graph)


def hear(conn, writer, llm, text, source, *, msg="m1", relation=None, target=None):
    """One message states one fact; source says whether it can be believed outright."""
    session = PostgresSession(conn)
    llm.queue(
        Extraction(
            facts=[
                ExtractedFact(text=text, confidence=0.9, source_message_id=msg, entities=["place"])
            ]
        )
    )
    if relation:
        llm.queue(Classification(relation=relation, target_memory_id=target, reason="test"))
    messages = [Message(id=msg, role="user", content=text, source=source)]
    return writer.add(session, messages, CALLER, actor="test").changes[0]


def status(conn, memory_id):
    session = PostgresSession(conn)
    return session.memories.get_memory(memory_id).status


def search(conn, query, **kwargs):
    """(text, status) of each hit."""
    session = PostgresSession(conn)
    searcher = MemorySearcher(HashingEmbedder(), NoGraph(), Settings(_env_file=None))
    hits = searcher.search(session, query, CALLER, actor="t", **kwargs).hits
    return [(h.memory.text, h.memory.status) for h in hits]


def believed(conn, query):
    """What is believed outright: unconfirmed facts left out."""
    return [text for text, _ in search(conn, query, include_unconfirmed=False)]


# --- Gating ---------------------------------------------------------------------------


def test_untrusted_fact_is_stored_unconfirmed_and_shown_flagged(conn, writer, llm, graph):
    change = hear(conn, writer, llm, "User lives in Andheri.", MUMBLED)

    assert change.status == "unconfirmed"
    # Shown by default, so the agent can ask about it; its status says it's unsure.
    assert search(conn, "where does the user live") == [("User lives in Andheri.", "unconfirmed")]
    assert search(conn, "where does the user live", include_unconfirmed=False) == []
    assert graph.recorded == []  # the graph holds current beliefs only


@pytest.mark.parametrize("source", [CLEAR, None])
def test_the_persons_own_words_are_believed(conn, writer, llm, source):
    # None: read from the role, which is "user".
    assert hear(conn, writer, llm, "User lives in Andheri.", source).status == "active"


def test_the_source_trust_is_kept_with_the_memory(conn, writer, llm, session):
    change = hear(conn, writer, llm, "User lives in Andheri.", MUMBLED)

    assert explain(session, change.memory_id).memory.trust == "external"


# --- Confirming by repetition --------------------------------------------------------


def test_the_person_saying_it_confirms_it(conn, writer, llm, graph):
    first = hear(conn, writer, llm, "User lives in Andheri.", MUMBLED)

    again = hear(
        conn,
        writer,
        llm,
        "User lives in Andheri.",
        CLEAR,
        msg="m2",
        relation=Relation.DUPLICATE,
        target=first.memory_id,
    )

    assert again.memory_id == first.memory_id
    assert again.status == "active"
    assert status(conn, first.memory_id) == "active"
    assert [r[0] for r in graph.recorded] == [first.memory_id]
    reasons = [r[0] for r in conn.execute("SELECT reason FROM audit_log ORDER BY seq")]
    assert "confirmed" in reasons


def test_another_untrusted_source_does_not_confirm_it(conn, writer, llm):
    first = hear(conn, writer, llm, "User lives in Andheri.", MUMBLED)

    hear(
        conn,
        writer,
        llm,
        "User lives in Andheri.",
        MUMBLED,
        msg="m2",
        relation=Relation.DUPLICATE,
        target=first.memory_id,
    )

    assert status(conn, first.memory_id) == "unconfirmed"


# --- Held changes ---------------------------------------------------------------------


@pytest.fixture
def moved(conn, writer, llm):
    """The person: lives in Pune. Then a document: lives in Bengaluru."""
    pune = hear(conn, writer, llm, "User lives in Pune.", CLEAR)
    bengaluru = hear(
        conn,
        writer,
        llm,
        "User lives in Bengaluru.",
        MUMBLED,
        msg="m2",
        relation=Relation.CONTRADICTS,
        target=pune.memory_id,
    )
    return pune.memory_id, bengaluru.memory_id


def test_untrusted_contradiction_does_not_touch_what_is_believed(conn, moved, session):
    pune, bengaluru = moved

    assert status(conn, pune) == "active"
    assert session.memories.get_memory(pune).valid_to is None
    assert status(conn, bengaluru) == "unconfirmed"
    assert session.memories.get_memory(bengaluru).previous_version_id == pune
    assert believed(conn, "where does the user live") == ["User lives in Pune."]


def test_confirming_applies_the_held_change(conn, moved, graph, session):
    pune, bengaluru = moved

    confirmation = gating.confirm(session, bengaluru, actor="test")
    gating.sync_graph_after_confirm(graph, confirmation)

    assert confirmation.superseded == pune
    assert status(conn, bengaluru) == "active"
    assert status(conn, pune) == "superseded"
    assert believed(conn, "where does the user live") == ["User lives in Bengaluru."]
    assert graph.dropped == [pune]


def test_rejecting_discards_it_and_keeps_the_old_belief(conn, moved, session):
    pune, bengaluru = moved

    rejected = gating.reject(session, bengaluru, actor="test")

    assert rejected.status == "rejected"
    assert rejected.valid_to is not None
    assert status(conn, pune) == "active"
    with pytest.raises(gating.NotUnconfirmed):
        gating.confirm(session, bengaluru, actor="test")


def test_a_held_change_does_not_resurrect_a_replaced_memory(conn, writer, llm, moved, session):
    pune, bengaluru = moved
    # Meanwhile the person says they live in Mumbai.
    mumbai = hear(
        conn,
        writer,
        llm,
        "User lives in Mumbai.",
        CLEAR,
        msg="m3",
        relation=Relation.CONTRADICTS,
        target=pune,
    )

    confirmation = gating.confirm(session, bengaluru, actor="test")

    assert confirmation.superseded is None  # Pune was already closed by Mumbai
    # Same confidence, so Mumbai vs Pune is a recorded conflict; confirming
    # Bengaluru later doesn't rewrite that.
    assert status(conn, mumbai.memory_id) == "conflicted"
    assert status(conn, pune) == "conflicted"


def test_only_unconfirmed_memories_can_be_confirmed(conn, moved, session):
    pune, _ = moved

    with pytest.raises(gating.NotUnconfirmed):
        gating.confirm(session, pune, actor="test")


def test_forget_covers_unconfirmed_and_rejected_memories(conn, moved, session):
    _, bengaluru = moved
    gating.reject(session, bengaluru, actor="test")

    receipt = forget_user(session, "caller-1", reason="ticket 3", actor="test")

    assert receipt.memories_forgotten == 2
    assert session.memories.get_memory(bengaluru).text is None


# --- HTTP -----------------------------------------------------------------------------


@pytest.fixture
def client(conn, graph):
    app = create_app()
    use_connection(app, conn)
    app.dependency_overrides[get_embedder] = HashingEmbedder
    app.dependency_overrides[get_graph] = lambda: graph
    return TestClient(app)


def test_confirm_and_reject_endpoints(client, conn, moved):
    pune, bengaluru = moved

    assert client.post(f"/memories/{pune}/reject").status_code == 409
    confirmed = client.post(f"/memories/{bengaluru}/confirm")
    assert confirmed.status_code == 200
    assert confirmed.json()["status"] == "active"
    assert client.post(f"/memories/{bengaluru}/confirm").status_code == 409
    missing = "00000000-0000-0000-0000-000000000000"
    assert client.post(f"/memories/{missing}/confirm").status_code == 404


def test_search_endpoint_shows_unconfirmed_unless_told_not_to(client, conn, writer, llm):
    hear(conn, writer, llm, "User lives in Andheri.", MUMBLED)

    def texts(**extra):
        body = {"user_id": "caller-1", "query": "where does the user live", **extra}
        return [
            h["memory"]["status"] for h in client.post("/memories/search", json=body).json()["hits"]
        ]

    assert texts() == ["unconfirmed"]
    assert texts(include_unconfirmed=False) == []

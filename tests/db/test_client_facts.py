"""Facts an application extracted itself: its kinds, metadata, status and provenance,
still reconciled by memory_layer. Also: expiry and reconciling across sessions."""

from datetime import UTC, datetime, timedelta

import pytest
from fakes import HashingEmbedder, ScriptedLLM, use_connection
from fastapi.testclient import TestClient

from memory_layer.config import Settings
from memory_layer.main import create_app
from memory_layer.memory.forget import forget_user
from memory_layer.memory.graph import NoGraph
from memory_layer.memory.inspect import explain
from memory_layer.memory.models import Classification, ClientFact, Relation, Scope
from memory_layer.memory.prefetch import prefetch
from memory_layer.memory.search import MemorySearcher
from memory_layer.memory.write import MemoryWriter
from memory_layer.routes.memories import get_embedder, get_memory_writer
from memory_layer.storage.postgres import PostgresSession

CALLER = Scope(user_id="caller-1")


@pytest.fixture
def llm():
    return ScriptedLLM()


@pytest.fixture
def writer(llm):
    return MemoryWriter(llm, HashingEmbedder(), Settings(_env_file=None))


def send(conn, writer, llm, *, scope=CALLER, classify=None, **fact):
    session = PostgresSession(conn)
    fact.setdefault("confidence", 0.9)
    fact.setdefault("source_message_id", "call_1:t1")
    if classify:
        llm.queue(classify)
    return writer.add_facts(session, [ClientFact(**fact)], scope, actor="test").changes[0]


def test_client_facts_keep_their_kind_metadata_and_provenance(conn, writer, llm, session):
    change = send(
        conn,
        writer,
        llm,
        text="User's pincode is 400076.",
        kind="profile",
        metadata={"field": "pincode"},
        source_excerpt="mera pincode 400076 hai",
        extra={
            "original_text": "mera pincode 400076 hai",
            "language": "hi-Latn",
            "stt_confidence": 0.93,
        },
    )

    memory = session.memories.get_memory(change.memory_id)
    assert (memory.kind, memory.metadata, memory.item_state) == (
        "profile",
        {"field": "pincode"},
        None,
    )
    [source] = explain(session, change.memory_id).sources
    assert source.extractor_model == "client"
    assert source.prompt_version.startswith("client/")
    assert source.source_excerpt == "mera pincode 400076 hai"
    assert source.extra["stt_confidence"] == 0.93
    assert llm.calls == []  # no extraction call, and nothing to compare with yet


def test_lifecycle_kinds_start_open(conn, writer, llm, session):
    change = send(
        conn, writer, llm, text="Fan making noise.", kind="issue", metadata={"status": "open"}
    )

    assert session.memories.get_memory(change.memory_id).item_state == "open"


def test_client_can_send_a_fact_as_unconfirmed(conn, writer, llm):
    change = send(conn, writer, llm, text="User lives in Andheri.", status="unconfirmed")

    assert change.status == "unconfirmed"


def test_client_facts_are_still_reconciled(conn, writer, llm, session):
    old = send(conn, writer, llm, text="User lives in Pune.", confidence=0.6)

    new = send(
        conn,
        writer,
        llm,
        text="User lives in Bengaluru.",
        confidence=0.95,
        classify=Classification(
            relation=Relation.CONTRADICTS, target_memory_id=old.memory_id, reason="moved"
        ),
    )

    assert session.memories.get_memory(old.memory_id).status == "superseded"
    assert session.memories.get_memory(new.memory_id).status == "active"


def test_an_unlabelled_new_version_keeps_its_kind(conn, writer, llm, session):
    promise = send(
        conn,
        writer,
        llm,
        text="Agent will call back.",
        kind="commitment",
        metadata={"due_at": "2024-03-16"},
    )

    update = send(
        conn,
        writer,
        llm,
        text="Agent will call back on Saturday.",
        classify=Classification(
            relation=Relation.REFINES, target_memory_id=promise.memory_id, reason="date"
        ),
    )

    memory = session.memories.get_memory(update.memory_id)
    assert (update.kind, memory.kind, memory.item_state) == ("commitment", "commitment", "open")


def test_a_labelled_new_version_keeps_its_own_kind(conn, writer, llm):
    old = send(conn, writer, llm, text="User likes tea.", kind="preference")

    new = send(
        conn,
        writer,
        llm,
        text="User likes green tea.",
        kind="profile",
        classify=Classification(
            relation=Relation.REFINES, target_memory_id=old.memory_id, reason="detail"
        ),
    )

    assert new.kind == "profile"


def test_a_later_session_reconciles_with_an_earlier_one(conn, writer, llm, session):
    call_1 = Scope(user_id="caller-1", session_id="call_1")
    call_2 = Scope(user_id="caller-1", session_id="call_2")
    old = send(conn, writer, llm, scope=call_1, text="User lives in Pune.", confidence=0.6)

    new = send(
        conn,
        writer,
        llm,
        scope=call_2,
        text="User lives in Bengaluru.",
        confidence=0.95,
        source_message_id="call_2:t4",
        classify=Classification(
            relation=Relation.CONTRADICTS, target_memory_id=old.memory_id, reason="moved"
        ),
    )

    assert session.memories.get_memory(old.memory_id).status == "superseded"
    assert session.memories.get_memory(new.memory_id).session_id == "call_2"


def test_expired_memories_disappear_everywhere(conn, writer, llm, session):
    past = datetime.now(UTC) - timedelta(minutes=1)
    send(conn, writer, llm, text="User is travelling this week.", expires_at=past)
    searcher = MemorySearcher(HashingEmbedder(), NoGraph(), Settings(_env_file=None))

    assert searcher.search(session, "travelling", CALLER, actor="t").hits == []
    assert prefetch(session, "caller-1", actor="t").recent_facts == []
    # and a new fact isn't compared with it
    send(conn, writer, llm, text="User is travelling this week.", source_message_id="t2")
    assert llm.calls == []


def test_forget_clears_metadata_and_provenance_extra(conn, writer, llm, session):
    change = send(
        conn,
        writer,
        llm,
        text="User's pincode is 400076.",
        metadata={"field": "pincode"},
        extra={"original_text": "400076 hai"},
    )

    forget_user(session, "caller-1", reason="ticket 5", actor="test")

    assert session.memories.get_memory(change.memory_id).metadata == {}
    extra = conn.execute("SELECT extra FROM provenance").fetchone()[0]
    assert extra == {}


# --- HTTP ----------------------------------------------------------------------------


@pytest.fixture
def client(conn, llm):
    app = create_app()
    use_connection(app, conn)
    app.dependency_overrides[get_embedder] = HashingEmbedder
    app.dependency_overrides[get_memory_writer] = lambda: MemoryWriter(
        llm, HashingEmbedder(), Settings(_env_file=None)
    )
    return TestClient(app)


def test_add_endpoint_takes_facts(client):
    response = client.post(
        "/memories/add",
        json={
            "user_id": "caller-1",
            "facts": [
                {
                    "text": "User prefers Hindi.",
                    "kind": "preference",
                    "confidence": 0.9,
                    "source_message_id": "call_1:t2",
                    "status": "unconfirmed",
                }
            ],
        },
    )

    assert response.status_code == 200
    change = response.json()["changes"][0]
    assert (change["kind"], change["status"]) == ("preference", "unconfirmed")


@pytest.mark.parametrize(
    "body",
    [
        {"user_id": "u"},
        {
            "user_id": "u",
            "messages": [{"role": "user", "content": "hi"}],
            "facts": [{"text": "x", "confidence": 0.9, "source_message_id": "m"}],
        },
    ],
)
def test_add_needs_exactly_one_of_messages_or_facts(client, body):
    assert client.post("/memories/add", json=body).status_code == 422

import pytest
from fakes import HashingEmbedder, ScriptedLLM, use_connection
from fastapi.testclient import TestClient

from memory_layer.config import Settings
from memory_layer.llm.client import LLMError
from memory_layer.main import create_app
from memory_layer.memory.models import ExtractedFact, Extraction, Relation
from memory_layer.memory.write import MemoryWriter
from memory_layer.routes.memories import get_memory_writer
from memory_layer.storage.postgres import PostgresSession


@pytest.fixture
def llm():
    return ScriptedLLM()


@pytest.fixture
def client(conn, llm):
    app = create_app()
    use_connection(app, conn)
    app.dependency_overrides[get_memory_writer] = lambda: MemoryWriter(
        llm, HashingEmbedder(), Settings(_env_file=None)
    )
    return TestClient(app)


def test_add_returns_what_changed(client, llm):
    llm.queue(
        Extraction(
            facts=[
                ExtractedFact(text="User lives in Pune.", confidence=0.9, source_message_id="a1")
            ]
        )
    )

    response = client.post(
        "/memories/add",
        json={
            "user_id": "asha",
            "messages": [{"id": "a1", "role": "user", "content": "I live in Pune."}],
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["facts_extracted"] == 1
    assert body["changes"][0]["relation"] == "NEW"
    assert body["changes"][0]["status"] == "active"


def test_add_generates_message_ids_when_missing(client, llm, conn):
    def extraction_citing_first_message(*, system, user, schema):
        message_id = user.split("[", 1)[1].split("]", 1)[0]
        return Extraction(
            facts=[
                ExtractedFact(text="User likes tea.", confidence=0.9, source_message_id=message_id)
            ]
        )

    llm.generate = extraction_citing_first_message

    response = client.post(
        "/memories/add",
        json={
            "user_id": "asha",
            "messages": [{"role": "user", "content": "I like tea."}],
        },
    )

    assert response.status_code == 200
    source = conn.execute("SELECT source_message_id FROM provenance").fetchone()[0]
    assert source.startswith("msg-")


def test_a_retried_add_without_ids_changes_nothing(client, llm, conn):
    def extraction_citing_first_message(*, system, user, schema):
        if schema is not Extraction:
            (memory_id,) = conn.execute("SELECT id FROM memories").fetchone()
            return schema(relation=Relation.DUPLICATE, target_memory_id=memory_id, reason="same")
        message_id = user.split("[", 1)[1].split("]", 1)[0]
        return Extraction(
            facts=[
                ExtractedFact(text="User likes tea.", confidence=0.8, source_message_id=message_id)
            ]
        )

    llm.generate = extraction_citing_first_message
    body = {"user_id": "asha", "messages": [{"role": "user", "content": "I like tea."}]}

    first = client.post("/memories/add", json=body)
    retry = client.post("/memories/add", json=body)

    assert first.status_code == retry.status_code == 200
    assert retry.json()["changes"][0]["relation"] == "DUPLICATE"
    assert conn.execute("SELECT count(*), max(confidence) FROM memories").fetchone() == (1, 0.8)
    assert conn.execute("SELECT count(*) FROM turns").fetchone()[0] == 1


def test_a_fact_whose_comparison_fails_is_reported_and_the_rest_are_kept(client, llm, conn):
    def extract_two_then_fail(*, system, user, schema):
        if schema is Extraction:
            return Extraction(
                facts=[
                    ExtractedFact(
                        text="User lives in Pune.", confidence=0.9, source_message_id="a1"
                    ),
                    ExtractedFact(text="User likes tea.", confidence=0.9, source_message_id="a2"),
                ]
            )
        raise LLMError("model down")  # comparing the second with the first

    llm.generate = extract_two_then_fail
    response = client.post(
        "/memories/add",
        json={
            "user_id": "asha",
            "messages": [
                {"id": "a1", "role": "user", "content": "I live in Pune."},
                {"id": "a2", "role": "user", "content": "I like tea."},
            ],
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert [c["relation"] for c in body["changes"]] == ["NEW"]
    assert body["failed"] == [{"source_message_id": "a2", "error": "model down"}]
    assert conn.execute("SELECT count(*) FROM memories").fetchone()[0] == 1


def test_add_without_scope_is_rejected(client):
    response = client.post(
        "/memories/add",
        json={
            "messages": [{"role": "user", "content": "hello"}],
        },
    )

    assert response.status_code == 422


def test_llm_failure_is_a_bad_gateway(client, llm):
    def failing(**_):
        raise LLMError("model down")

    llm.generate = failing

    response = client.post(
        "/memories/add",
        json={
            "user_id": "asha",
            "messages": [{"role": "user", "content": "hi"}],
        },
    )

    assert response.status_code == 502


@pytest.mark.parametrize(
    "body",
    [
        {"messages": [{"role": "user", "content": "hi"}] * 501},
        {"messages": [{"role": "user", "content": "x" * 20_001}]},
        {"facts": [{"text": "x", "confidence": 0.9, "source_message_id": "m"}] * 201},
        {"facts": [{"text": "x" * 4001, "confidence": 0.9, "source_message_id": "m"}]},
    ],
    ids=["too many messages", "message too long", "too many facts", "fact too long"],
)
def test_oversized_adds_are_refused_before_any_llm_call(client, body):
    response = client.post("/memories/add", json={"user_id": "asha", **body})

    assert response.status_code == 422


class WatchingLLM(ScriptedLLM):
    """Notes how many pooled connections are checked out whenever it is called."""

    def __init__(self, checked_out):
        super().__init__()
        self.checked_out = checked_out
        self.seen = []

    def generate(self, *, system, user, schema):
        self.seen.append(self.checked_out[0])
        return super().generate(system=system, user=user, schema=schema)


def test_add_holds_no_connection_while_the_llm_works(conn):
    from contextlib import contextmanager

    from memory_layer.db import get_session, get_sessions
    from memory_layer.memory.models import Classification, Relation

    checked_out = [0]

    @contextmanager
    def pooled():
        checked_out[0] += 1
        try:
            yield PostgresSession(conn)
        finally:
            checked_out[0] -= 1

    def held_for_the_request():
        raise AssertionError("add must not hold a connection for the whole request")

    llm = WatchingLLM(checked_out)
    writer = MemoryWriter(llm, HashingEmbedder(), Settings(_env_file=None))
    app = create_app()
    app.dependency_overrides[get_session] = held_for_the_request
    app.dependency_overrides[get_sessions] = lambda: pooled
    app.dependency_overrides[get_memory_writer] = lambda: writer
    client = TestClient(app)
    fact = ExtractedFact(text="User lives in Pune.", confidence=0.9, source_message_id="a1")
    llm.queue(Extraction(facts=[fact]))
    first = {"user_id": "asha", "messages": [{"id": "a1", "role": "user", "content": "Pune"}]}
    assert client.post("/memories/add", json=first).status_code == 200

    # A second, similar fact: extraction and then a comparison call.
    again = ExtractedFact(text="User lives in Pune.", confidence=0.9, source_message_id="a2")
    llm.queue(Extraction(facts=[again]))
    target = conn.execute("SELECT id FROM memories").fetchone()[0]
    llm.queue(Classification(relation=Relation.DUPLICATE, target_memory_id=target, reason="t"))
    second = {"user_id": "asha", "messages": [{"id": "a2", "role": "user", "content": "Pune"}]}
    assert client.post("/memories/add", json=second).status_code == 200

    assert len(llm.seen) == 3  # two extractions, one comparison
    assert llm.seen == [0, 0, 0]
    assert checked_out[0] == 0

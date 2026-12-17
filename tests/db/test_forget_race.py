"""A forget that commits while a write for the same user is in flight (memory/owners.py).
The fakes below run the forget at the moment a real one would land: during the LLM
call, or while a document is embedded."""

import pytest
from fakes import HashingEmbedder, ScriptedLLM
from test_screening_gaps import NEW, bearer, client, llm  # noqa: F401  (fixtures)

from memory_layer.config import Settings
from memory_layer.memory.documents import DocumentIngester, DocumentInput
from memory_layer.memory.forget import forget_user
from memory_layer.memory.models import ExtractedFact, Extraction, Message, Scope
from memory_layer.memory.owners import UserForgotten, write_window
from memory_layer.memory.write import MemoryWriter

ASHA = Scope(user_id="asha")
SAID = [Message(id="m1", role="user", content="I moved to Pune. My code is 4417.")]
FACTS = Extraction(
    facts=[
        ExtractedFact(text="User lives in Pune.", confidence=0.9, source_message_id="m1"),
        ExtractedFact(text="User's door code is 4417.", confidence=0.9, source_message_id="m1"),
    ]
)


class ForgetsDuringTheCall(ScriptedLLM):
    """An LLM that takes long enough for the person to be forgotten meanwhile."""

    def __init__(self, session, *responses):
        super().__init__(*responses)
        self.session = session

    def generate(self, *, system, user, schema):
        forget_user(self.session, "asha", reason="ticket 1", actor="ops")
        self.session = None  # once
        return super().generate(system=system, user=user, schema=schema)


def stored(conn):
    memories = conn.execute(
        "SELECT count(*) FROM memories WHERE user_id = 'asha' AND forgotten_at IS NULL"
    ).fetchone()[0]
    turns = conn.execute(
        "SELECT count(*) FROM turns WHERE user_id = 'asha' AND forgotten_at IS NULL"
    ).fetchone()[0]
    return memories, turns


def test_an_add_overtaken_by_a_forget_writes_nothing_after_it(conn, session):
    model = ForgetsDuringTheCall(session, FACTS)
    writer = MemoryWriter(model, HashingEmbedder(), Settings(_env_file=None))

    result = writer.add(session, SAID, ASHA, actor="agent")

    assert stored(conn) == (0, 0)  # no memory, no turn written after the receipt
    assert result.changes == []
    assert [f.source_message_id for f in result.failed] == ["m1", "m1"]
    assert all("forgotten while the request ran" in f.error for f in result.failed)


def test_an_add_that_starts_after_the_forget_writes_normally(conn, session):
    # User ids get reused: a request that starts after the forget is a new start.
    forget_user(session, "asha", reason="ticket 1", actor="ops")
    writer = MemoryWriter(ScriptedLLM(FACTS, NEW), HashingEmbedder(), Settings(_env_file=None))

    result = writer.add(session, SAID, ASHA, actor="agent")

    assert len(result.changes) == 2 and stored(conn) == (2, 1)


def test_a_forget_for_someone_else_doesnt_stop_the_write(conn, session):
    class ForgetsRavi(ForgetsDuringTheCall):
        def generate(self, *, system, user, schema):
            forget_user(self.session, "ravi", reason="ticket 2", actor="ops")
            return ScriptedLLM.generate(self, system=system, user=user, schema=schema)

    writer = MemoryWriter(
        ForgetsRavi(session, FACTS, NEW), HashingEmbedder(), Settings(_env_file=None)
    )

    assert len(writer.add(session, SAID, ASHA, actor="agent").changes) == 2


def test_a_document_overtaken_while_embedding_is_not_stored(conn, session):
    class ForgetsWhileEmbedding(HashingEmbedder):
        def embed(self, texts):
            forget_user(session, "asha", reason="ticket 1", actor="ops")
            return super().embed(texts)

    ingester = DocumentIngester(ForgetsWhileEmbedding(), Settings(_env_file=None))

    with pytest.raises(UserForgotten):
        ingester.ingest(
            session,
            ASHA,
            DocumentInput(text="The lease ends in March."),
            source_type="text",
            actor="t",
        )
    (documents,) = conn.execute("SELECT count(*) FROM documents WHERE user_id = 'asha'").fetchone()
    assert documents == 0


def test_one_window_spans_a_whole_request(conn, session):
    # A document ingest calls the writer once per batch: a forget between two batches
    # must stop the later ones, so the window opens once, at the first write.
    writer = MemoryWriter(ScriptedLLM(FACTS), HashingEmbedder(), Settings(_env_file=None))
    with write_window(session):
        forget_user(session, "asha", reason="ticket 1", actor="ops")
        result = writer.add(session, SAID, ASHA, actor="agent")
    assert result.changes == [] and stored(conn) == (0, 0)


def test_over_the_api_it_answers_with_what_was_dropped_not_an_error(client, conn, llm):  # noqa: F811
    admin = bearer(conn, "ops")
    from memory_layer.storage.postgres import PostgresSession

    forgets = ForgetsDuringTheCall(PostgresSession(conn), FACTS)
    llm.generate = forgets.generate  # the app's writer uses this fake

    response = client.post(
        "/memories/add",
        json={"user_id": "asha", "messages": [{"id": "m1", "role": "user", "content": "Hi"}]},
        headers=admin,
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["changes"] == [] and len(body["failed"]) == 2
    assert stored(conn) == (0, 0)

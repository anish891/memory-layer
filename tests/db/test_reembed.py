"""Which model made the stored vectors (migration 0033), readiness when it changes, and
python -m memory_layer.reembed."""

import numpy as np
import pytest
from fakes import HashingEmbedder
from seeding import seed

from memory_layer import reembed as cli
from memory_layer.memory.models import Message, Scope
from memory_layer.reembed import reembed
from memory_layer.storage.postgres import PostgresStorage


class OtherModel:
    """A different "model": every vector points the same way, so a re-embed shows."""

    def embed(self, texts):
        vectors = np.zeros((len(texts), 384), dtype=np.float32)
        vectors[:, 0] = 1.0
        return vectors


def vector_of(conn, text):
    (vector,) = conn.execute("SELECT embedding FROM memories WHERE text = %s", (text,)).fetchone()
    return vector.to_numpy()


def test_readiness_records_the_model_then_refuses_another(database_url):
    storage = PostgresStorage(database_url)
    try:
        with storage.connection() as conn:
            conn.execute("DELETE FROM vector_space")
        assert storage.readiness("model-a") == "ok"  # the first check records it
        assert storage.readiness("model-a") == "ok"
        assert storage.readiness("model-b") == "embedding model changed"
        assert storage.readiness() == "ok"  # no model given: not checked
    finally:
        with storage.connection() as conn:
            conn.execute("DELETE FROM vector_space")
        storage.close()


def test_reembed_rewrites_every_kind_and_records_the_model(conn, session):
    seed(conn, "User lives in Pune.", scope=Scope(user_id="asha"))
    said = Message(id="m1", role="user", content="I moved to Pune.", timestamp="8 May 2023")
    session.turns.insert_turns(Scope(user_id="asha"), [said], HashingEmbedder().embed(["x"]), {})
    before = vector_of(conn, "User lives in Pune.")

    counts = reembed(session, OtherModel(), "model-b", batch=1)

    assert counts["memory"] == 1 and counts["turn"] == 1
    after = vector_of(conn, "User lives in Pune.")
    assert not np.allclose(before, after) and after[0] == pytest.approx(1.0)
    assert session.vectors.model() == "model-b"


def test_turns_and_chunks_are_rebuilt_from_the_text_they_were_embedded_from(conn, session):
    from memory_layer.memory.write import turn_text

    said = Message(id="m1", role="Asha", content="I moved to Pune.", timestamp="8 May 2023")
    session.turns.insert_turns(Scope(user_id="asha"), [said], HashingEmbedder().embed(["x"]), {})

    [(_, text)] = session.vectors.page("turn", after=None, limit=10)

    assert text == turn_text(said)


def test_the_command_checks_without_changing_anything(conn, session, monkeypatch, capsys):
    from contextlib import contextmanager

    @contextmanager
    def same(_settings):
        yield session

    monkeypatch.setattr(cli, "script_session", same)
    session.vectors.set_model("some-old-model")

    assert cli.main(["--check"]) == 1
    out = capsys.readouterr().out
    assert "recorded model:   some-old-model" in out
    assert session.vectors.model() == "some-old-model"

    monkeypatch.setattr(cli, "_embedder", lambda _settings: OtherModel())
    assert cli.main([]) == 0
    assert session.vectors.model() != "some-old-model"


def test_a_chunk_is_rebuilt_as_title_heading_and_text(conn, session):
    from memory_layer.config import Settings
    from memory_layer.memory.documents import DocumentIngester, DocumentInput

    DocumentIngester(HashingEmbedder(), Settings(_env_file=None)).ingest(
        session,
        Scope(user_id="asha"),
        DocumentInput(text="# Refunds\nRefunds take 14 days."),
        source_type="text",
        actor="t",
        title="Handbook",
    )

    [(_, text)] = session.vectors.page("chunk", after=None, limit=10)

    assert text == "Handbook\nRefunds\nRefunds take 14 days."

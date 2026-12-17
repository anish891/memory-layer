"""Disconnecting a connector: plain (it stops; what it taught stays) or with forget
(everything it taught is undone and erased, under one receipt the audit log proves)."""

from datetime import UTC, datetime, timedelta

import pytest
from fakes import HashingEmbedder, ScriptedLLM, use_connection
from fastapi.testclient import TestClient

from memory_layer.audit.chain import Anchor
from memory_layer.audit.log import verify_log
from memory_layer.auth import create_key
from memory_layer.config import Settings, get_settings
from memory_layer.main import create_app
from memory_layer.memory.connectors import (
    NothingToDisconnect,
    create_connector,
    disconnect,
    get_connector,
)
from memory_layer.memory.documents import DocumentIngester, DocumentInput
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

ASHA = Scope(user_id="asha")
SETTINGS = Settings(_env_file=None, chunk_target_tokens=60, chunk_overlap_tokens=10)


def fact(text, label, confidence=0.9):
    return ExtractedFact(text=text, confidence=confidence, source_message_id=label)


def classified(relation, target=None):
    return Classification(relation=relation, target_memory_id=target, reason="t")


def push(session, llm, connector, text, external_id, *responses):
    llm.queue(*responses)
    return DocumentIngester(HashingEmbedder(), SETTINGS).ingest(
        session,
        ASHA,
        DocumentInput(text=text),
        source_type="upload",
        actor="t",
        external_id=external_id,
        trust="user",  # her own notes: facts apply at once, so there is something to restore
        writer=MemoryWriter(llm, HashingEmbedder(), SETTINGS),
        connector_id=connector.id,
    )


@pytest.fixture
def taught(session):
    """Asha said she lives in Pune and prefers email. A connector then brought notes
    saying Mumbai (replacing Pune) and email (a second source), and a refund policy
    nothing else mentions. Another document, not the connector's, says she likes tea."""
    said = MemoryWriter(
        ScriptedLLM(
            Extraction(
                facts=[
                    fact("Asha lives in Pune.", "m1", 0.6),
                    fact("Asha prefers email.", "m1"),
                ]
            ),
            classified(Relation.NEW),
        ),
        HashingEmbedder(),
        SETTINGS,
    ).add(
        session,
        [Message(id="m1", role="user", content="I live in Pune and prefer email.")],
        ASHA,
        actor="t",
    )
    pune, email = [c.memory_id for c in said.changes]
    connector = create_connector(session, ASHA, type="gdrive", name="Notes", actor="t")
    llm = ScriptedLLM()
    notes = push(
        session,
        llm,
        connector,
        "Asha moved to Mumbai and prefers email.",
        "drive:notes",
        Extraction(
            facts=[fact("Asha lives in Mumbai.", "c1", 0.95), fact("Asha prefers email.", "c1")]
        ),
        classified(Relation.CONTRADICTS, pune),
        classified(Relation.DUPLICATE, email),
    )
    policy = push(
        session,
        llm,
        connector,
        "Acme refunds take 14 days.",
        "drive:policy",
        Extraction(facts=[fact("Acme refunds take 14 days.", "c1")]),
        classified(Relation.NEW),
    )
    mumbai = next(c.memory_id for c in notes.facts.changes if c.memory_id != email)
    refunds = policy.facts.changes[0].memory_id
    DocumentIngester(HashingEmbedder(), SETTINGS).ingest(
        session, ASHA, DocumentInput(text="Asha likes tea."), source_type="text", actor="t"
    )
    return {
        "connector": get_connector(session, connector.id),
        "pune": pune,
        "email": email,
        "mumbai": mumbai,
        "refunds": refunds,
        "documents": [notes.document_id, policy.document_id],
    }


def status(session, memory_id):
    return session.memories.existing_memory(memory_id).status


def test_forget_undoes_and_erases_what_the_connector_taught(conn, session, taught):
    receipt = disconnect(session, taught["connector"], forget=True, reason="ticket 11", actor="t")

    assert (receipt.documents_forgotten, receipt.chunks_forgotten) == (2, 2)
    assert sorted(receipt.memories_reverted) == sorted([taught["mumbai"], taught["refunds"]])
    assert sorted(receipt.memories_forgotten) == sorted(receipt.memories_reverted)
    assert receipt.memories_restored == [taught["pune"]]
    assert receipt.memories_kept == [taught["email"]]
    assert status(session, taught["pune"]) == "active"  # came back
    assert status(session, taught["email"]) == "active"  # its own word stands
    assert status(session, taught["mumbai"]) == "forgotten"
    assert conn.execute("SELECT status FROM connectors").fetchone() == ("disconnected",)
    report = verify_log(session, Anchor(seq=receipt.audit_seq, hash=receipt.chain_head))
    assert report.ok and report.anchor and report.anchor.matches
    [(payload,)] = conn.execute(
        "SELECT payload_json FROM audit_log WHERE action = 'CONNECTOR_DISCONNECT'"
    ).fetchall()
    assert payload["memories_forgotten"] == 2 and payload["documents_forgotten"] == 2


def test_nothing_the_connector_brought_remains_readable(conn, session, taught):
    disconnect(session, taught["connector"], forget=True, reason="ticket 11", actor="t")
    docs = taught["documents"]

    checks = {
        "documents": "SELECT count(*) FROM documents WHERE id = ANY(%s) AND "
        "(title IS NOT NULL OR external_id IS NOT NULL OR metadata <> '{}')",
        "versions": "SELECT count(*) FROM document_versions WHERE document_id = ANY(%s) AND "
        "(text IS NOT NULL OR content_hash IS NOT NULL)",
        "chunks": "SELECT count(*) FROM chunks WHERE document_id = ANY(%s) AND "
        "(text IS NOT NULL OR heading IS NOT NULL OR embedding IS NOT NULL)",
        "excerpts": "SELECT count(*) FROM provenance WHERE chunk_id IN "
        "(SELECT id FROM chunks WHERE document_id = ANY(%s)) AND "
        "(source_excerpt IS NOT NULL OR relation_reason IS NOT NULL OR extra <> '{}')",
    }
    for name, query in checks.items():
        assert conn.execute(query, (docs,)).fetchone() == (0,), name
    forgotten = [taught["mumbai"], taught["refunds"]]
    assert conn.execute(
        "SELECT count(*) FROM memories WHERE id = ANY(%s) AND text IS NOT NULL", (forgotten,)
    ).fetchone() == (0,)
    # What wasn't the connector's is untouched: her own words, and the other document.
    assert conn.execute(
        "SELECT source_excerpt FROM provenance WHERE memory_id = %s AND chunk_id IS NULL",
        (taught["email"],),
    ).fetchone() == ("I live in Pune and prefer email.",)
    assert conn.execute(
        "SELECT title IS NULL, status FROM documents WHERE connector_id IS NULL"
    ).fetchone() == (True, "active")


def test_its_chunks_are_never_returned_again(session, taught):
    disconnect(session, taught["connector"], forget=True, reason="ticket 11", actor="t")
    searcher = MemorySearcher(HashingEmbedder(), NoGraph(), SETTINGS)

    for as_of in (None, datetime.now(UTC) + timedelta(seconds=1)):
        found = searcher.search(session, "mumbai refunds", ASHA, actor="t", chunks_k=5, as_of=as_of)
        assert {h.chunk.text for h in found.chunks or []} <= {"Asha likes tea."}


def test_a_plain_disconnect_keeps_what_it_taught_and_refuses_more(session, taught):
    receipt = disconnect(
        session, taught["connector"], forget=False, reason="paused for good", actor="t"
    )
    searcher = MemorySearcher(HashingEmbedder(), NoGraph(), SETTINGS)

    assert (receipt.documents_forgotten, receipt.memories_reverted) == (0, [])
    assert status(session, taught["mumbai"]) == "active"
    found = searcher.search(session, "refunds", ASHA, actor="t", chunks_k=3)
    assert any("refunds" in (h.chunk.text or "") for h in found.chunks or [])
    with pytest.raises(NothingToDisconnect):
        disconnect(
            session,
            get_connector(session, taught["connector"].id),
            forget=False,
            reason="again",
            actor="t",
        )


def test_forget_after_a_plain_disconnect_and_forgetting_twice(session, taught):
    disconnect(session, taught["connector"], forget=False, reason="stop", actor="t")
    stopped = get_connector(session, taught["connector"].id)

    first = disconnect(session, stopped, forget=True, reason="erase", actor="t")
    second = disconnect(session, stopped, forget=True, reason="erase again", actor="t")

    assert first.documents_forgotten == 2 and len(first.memories_forgotten) == 2
    assert (second.documents_forgotten, second.chunks_forgotten) == (0, 0)
    assert second.memories_forgotten == [] and second.memories_reverted == []


def test_a_dry_run_changes_nothing(conn, session, taught):
    entries = conn.execute("SELECT count(*) FROM audit_log").fetchone()

    receipt = disconnect(
        session, taught["connector"], forget=True, reason="what if", actor="t", dry_run=True
    )

    assert receipt.dry_run and receipt.documents_forgotten == 2 and receipt.audit_seq is None
    assert status(session, taught["mumbai"]) == "active"
    assert status(session, taught["pune"]) == "superseded"
    assert conn.execute("SELECT status FROM connectors").fetchone() == ("active",)
    assert conn.execute("SELECT count(*) FROM audit_log").fetchone() == entries
    assert conn.execute("SELECT count(*) FROM documents WHERE status = 'forgotten'").fetchone() == (
        0,
    )


# --- The API -------------------------------------------------------------------------------


@pytest.fixture
def keyed(conn, monkeypatch):
    monkeypatch.setenv("MEMORY_LAYER_AUTH_REQUIRED", "true")
    get_settings.cache_clear()
    app = create_app()
    use_connection(app, conn)
    app.dependency_overrides[get_embedder] = HashingEmbedder
    session = PostgresSession(conn)

    def key(name, prefix=None):
        role = "agent" if prefix else "admin"
        # These keys erase (disconnect, delete): an agent key must be made to.
        token = create_key(
            session, name=name, role=role, user_prefix=prefix, actor="t", access="erase"
        ).key
        return {"Authorization": f"Bearer {token}"}

    return TestClient(app), key


def test_disconnecting_over_the_api(keyed):
    client, key = keyed
    acme, other, admin = key("acme", "acme:"), key("other", "other:"), key("root")
    cid = client.post(
        "/connectors",
        json={"user_id": "acme:asha", "type": "url", "name": "Pages"},
        headers=acme,
    ).json()["id"]
    agent_only = client.post(
        "/connectors",
        json={"agent_id": "bot", "type": "url", "name": "Bot pages"},
        headers=admin,
    ).json()["id"]

    assert (
        client.post(
            f"/connectors/{cid}/disconnect", json={"reason": "x"}, headers=other
        ).status_code
        == 404
    )
    plain = client.post(f"/connectors/{cid}/disconnect", json={"reason": "x"}, headers=acme)
    assert plain.status_code == 200 and plain.json()["forget"] is False
    assert (
        client.post(f"/connectors/{cid}/disconnect", json={"reason": "x"}, headers=acme).status_code
        == 409
    )
    erased = client.post(
        f"/connectors/{cid}/disconnect", json={"reason": "x", "forget": True}, headers=acme
    )
    assert erased.status_code == 200 and erased.json()["chain_head"]
    assert (
        client.post(
            f"/connectors/{agent_only}/disconnect",
            json={"reason": "x", "forget": True},
            headers=admin,
        ).status_code
        == 422
    )

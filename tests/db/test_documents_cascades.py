"""What happens to what a document taught when it changes, is deleted or reverted:
facts only the old version stated are flagged (or reverted); facts the new version
repeats, or that have other sources, keep their belief; deleting or reverting a
document undoes what it alone taught and brings back what that replaced."""

from datetime import UTC, datetime, timedelta

import pytest
from fakes import HashingEmbedder, ScriptedLLM, use_connection
from fastapi.testclient import TestClient

from memory_layer.audit.chain import Anchor
from memory_layer.audit.log import verify_log
from memory_layer.auth import create_key
from memory_layer.config import Settings, get_settings
from memory_layer.main import create_app
from memory_layer.memory import gating
from memory_layer.memory.documents import (
    DocumentIngester,
    DocumentInput,
    delete_document,
    revert_documents,
)
from memory_layer.memory.graph import NoGraph
from memory_layer.memory.models import (
    Classification,
    ExtractedFact,
    Extraction,
    Message,
    Relation,
    Scope,
)
from memory_layer.memory.revert import RevertCriteria
from memory_layer.memory.search import MemorySearcher
from memory_layer.memory.write import MemoryWriter
from memory_layer.routes.documents import get_document_ingester
from memory_layer.routes.memories import get_embedder
from memory_layer.storage.postgres import PostgresSession

ASHA = Scope(user_id="asha")
SETTINGS = Settings(_env_file=None, chunk_target_tokens=60, chunk_overlap_tokens=10)


def fact(text, label="c1", confidence=0.9):
    return ExtractedFact(text=text, confidence=confidence, source_message_id=label)


def extraction(*facts):
    return Extraction(facts=list(facts))


def classified(relation, target=None):
    return Classification(relation=relation, target_memory_id=target, reason="t")


def ingest(session, llm, text, *, settings=SETTINGS, extract=True, **options):
    options.setdefault("source_type", "text")
    options.setdefault("actor", "test")
    options.setdefault("external_id", "kb:policy")
    writer = MemoryWriter(llm, HashingEmbedder(), settings) if extract else None
    return DocumentIngester(HashingEmbedder(), settings).ingest(
        session, ASHA, DocumentInput(text=text), writer=writer, **options
    )


def memory(session, memory_id):
    return session.memories.existing_memory(memory_id)


def learned(result):
    assert result.facts is not None
    return [change.memory_id for change in result.facts.changes]


# --- A new version ---------------------------------------------------------------------


def test_a_fact_only_the_old_version_stated_is_flagged(conn, session):
    llm = ScriptedLLM(
        extraction(fact("Acme refunds take 14 days.", "c1"), fact("Acme ships in 2 days.", "c2")),
        classified(Relation.NEW),
    )
    first = ingest(session, llm, "# Refunds\nRefunds: 14 days.\n\n# Shipping\nShips in 2 days.")
    refunds, shipping = learned(first)
    # Version 2 drops the refunds section and keeps shipping.
    llm.queue(
        extraction(fact("Acme ships in 2 days.", "c1")),
        classified(Relation.DUPLICATE, shipping),
    )

    second = ingest(session, llm, "# Shipping\nShips in 2 days.")

    assert second.facts_flagged == 1
    assert memory(session, refunds).source_changed_at is not None
    assert memory(session, shipping).source_changed_at is None
    assert memory(session, refunds).status == "unconfirmed"  # still believed, held
    [(payload,)] = conn.execute(
        "SELECT payload_json FROM audit_log WHERE action = 'UPDATE'"
    ).fetchall()
    assert payload == {
        "source_changed": True,
        "document_id": str(first.document_id),
        "version_id": str(second.version_id),
    }


def test_the_flag_shows_on_search_hits_only_when_set(session):
    llm = ScriptedLLM(extraction(fact("Acme refunds take 14 days.", "c1")))
    first = ingest(session, llm, "Refunds: 14 days.")
    [refunds] = learned(first)
    searcher = MemorySearcher(HashingEmbedder(), NoGraph(), SETTINGS)

    before = searcher.search(session, "refunds", ASHA, actor="t").model_dump(mode="json")
    llm.queue(extraction())
    ingest(session, llm, "Shipping: 2 days.")
    after = searcher.search(session, "refunds", ASHA, actor="t").model_dump(mode="json")

    assert "source_changed_at" not in before["hits"][0]["memory"]
    assert after["hits"][0]["memory"]["id"] == str(refunds)
    assert after["hits"][0]["memory"]["source_changed_at"]


def test_a_fact_with_another_source_is_not_flagged(session):
    llm = ScriptedLLM(extraction(fact("Asha prefers email.", "c1")))
    first = ingest(session, llm, "Asha prefers email.")
    [prefers] = learned(first)
    # Asha says it herself too.
    llm.queue(
        extraction(fact("Asha prefers email.", "m1")),
        classified(Relation.DUPLICATE, prefers),
    )
    MemoryWriter(llm, HashingEmbedder(), SETTINGS).add(
        session, [Message(id="m1", role="user", content="I prefer email.")], ASHA, actor="t"
    )
    llm.queue(extraction())

    second = ingest(session, llm, "Something else entirely.")

    assert second.facts_flagged == 0
    assert memory(session, prefers).source_changed_at is None


def test_revert_mode_brings_back_what_the_old_fact_replaced(session):
    revert = Settings(
        _env_file=None,
        chunk_target_tokens=60,
        chunk_overlap_tokens=10,
        document_changed_facts="revert",
    )
    writer = MemoryWriter(
        ScriptedLLM(extraction(fact("Asha lives in Pune.", "m1"))), HashingEmbedder(), revert
    )
    said = writer.add(
        session, [Message(id="m1", role="user", content="I live in Pune.")], ASHA, actor="t"
    )
    [pune] = [c.memory_id for c in said.changes]
    llm = ScriptedLLM(
        extraction(fact("Asha lives in Mumbai.", "c1")),
        classified(Relation.CONTRADICTS, pune),
    )
    first = ingest(session, llm, "Asha moved to Mumbai.", settings=revert)
    [mumbai] = learned(first)
    llm.queue(extraction())

    second = ingest(session, llm, "Nothing about addresses.", settings=revert)

    assert second.facts_reverted == 1 and second.facts_flagged == 0
    assert memory(session, mumbai).status == "reverted"
    assert memory(session, pune).status == "active"  # came back


def test_without_extraction_the_check_runs_at_once(session):
    llm = ScriptedLLM(extraction(fact("Acme refunds take 14 days.", "c1")))
    first = ingest(session, llm, "Refunds: 14 days.")
    [refunds] = learned(first)

    second = ingest(session, llm, "Refunds: 30 days.", extract=False)

    assert second.facts_flagged == 1
    assert memory(session, refunds).source_changed_at is not None


def test_while_chunks_are_pending_nothing_is_flagged_yet(session):
    capped = Settings(
        _env_file=None,
        chunk_target_tokens=60,
        chunk_overlap_tokens=10,
        document_max_extract_chunks=1,
    )
    llm = ScriptedLLM(extraction(fact("Acme refunds take 14 days.", "c1")))
    first = ingest(session, llm, "Refunds: 14 days.", settings=capped)
    [refunds] = learned(first)
    two_parts = "# A\nShipping: 2 days.\n\n# B\nReturns need a receipt."
    llm.queue(extraction())

    partial = ingest(session, llm, two_parts, settings=capped)
    assert partial.chunks_pending == 1 and partial.facts_flagged == 0
    assert memory(session, refunds).source_changed_at is None

    llm.queue(extraction())
    finished = ingest(session, llm, two_parts, settings=capped)
    assert finished.chunks_pending == 0 and finished.facts_flagged == 1


def test_a_later_version_stating_it_again_clears_the_flag(session):
    llm = ScriptedLLM(extraction(fact("Acme refunds take 14 days.", "c1")))
    [refunds] = learned(ingest(session, llm, "Refunds: 14 days."))
    llm.queue(extraction())
    ingest(session, llm, "Nothing about refunds.")
    assert memory(session, refunds).source_changed_at is not None
    llm.queue(
        extraction(fact("Acme refunds take 14 days.", "c1")),
        classified(Relation.DUPLICATE, refunds),
    )

    ingest(session, llm, "Refunds: 14 days, as before.")

    assert memory(session, refunds).source_changed_at is None


def test_confirming_clears_the_flag_and_rejecting_rejects(session):
    llm = ScriptedLLM(
        extraction(fact("Acme refunds take 14 days.", "c1"), fact("Acme ships in 2 days.", "c2")),
        classified(Relation.NEW),
    )
    refunds, shipping = learned(ingest(session, llm, "# A\nRefunds: 14 days.\n\n# B\nShips: 2."))
    llm.queue(extraction())
    ingest(session, llm, "Different text.")

    gating.confirm(session, refunds, actor="asha")
    gating.reject(session, shipping, actor="asha")

    assert memory(session, refunds).source_changed_at is None
    assert memory(session, refunds).status == "active"
    assert memory(session, shipping).status == "rejected"


# --- Deleting and reverting --------------------------------------------------------------


def _taught(session):
    """Pune said in conversation; her notes contradict it with Mumbai and also say she
    prefers email, which she said herself too."""
    writer = MemoryWriter(
        ScriptedLLM(
            extraction(
                fact("Asha lives in Pune.", "m1", confidence=0.6),
                fact("Asha prefers email.", "m1"),
            ),
            classified(Relation.NEW),
        ),
        HashingEmbedder(),
        SETTINGS,
    )
    said = writer.add(
        session,
        [Message(id="m1", role="user", content="I live in Pune and prefer email.")],
        ASHA,
        actor="t",
    )
    pune, email = [c.memory_id for c in said.changes]
    llm = ScriptedLLM(
        # Clearly stronger than Pune (outside the conflict margin), so it replaces it.
        extraction(fact("Asha lives in Mumbai.", "c1", 0.95), fact("Asha prefers email.", "c1")),
        classified(Relation.CONTRADICTS, pune),
        classified(Relation.DUPLICATE, email),
    )
    # Her own notes (trust user): a contradiction applies at once, instead of being held
    # until confirmed as an external document's would be.
    doc = ingest(session, llm, "Asha moved to Mumbai and prefers email.", trust="user")
    mumbai = next(m for m in learned(doc) if m != email)
    return doc, pune, mumbai, email


def test_deleting_undoes_what_the_document_alone_taught(conn, session):
    doc, pune, mumbai, email = _taught(session)
    assert memory(session, pune).status == "superseded"

    receipt = delete_document(session, doc.document_id, reason="ticket 3", actor="t")

    assert receipt is not None
    assert receipt.memories_reverted == [mumbai]
    assert receipt.memories_restored == [pune]
    assert receipt.memories_kept == [email]
    assert memory(session, pune).status == "active"
    assert memory(session, mumbai).status == "reverted"
    assert memory(session, email).status == "active"
    assert conn.execute(
        "SELECT count(*) FROM provenance WHERE memory_id = %s AND reverted_at IS NULL",
        (email,),
    ).fetchone() == (1,)  # its conversation source stands
    assert conn.execute("SELECT status, deleted_at IS NOT NULL FROM documents").fetchone() == (
        "deleted",
        True,
    )
    actions = [a for (a,) in conn.execute("SELECT action FROM audit_log ORDER BY seq")]
    assert actions[-3:] == ["REVERT", "RESTORE", "DOC_DELETE"]
    report = verify_log(session, Anchor(seq=receipt.audit_seq, hash=receipt.chain_head))
    assert report.ok and report.anchor and report.anchor.matches


def test_a_deleted_documents_chunks_are_gone_now_but_not_from_the_past(conn, session):
    llm = ScriptedLLM(extraction())
    doc = ingest(session, llm, "Refunds take 14 days.")
    conn.execute(
        "UPDATE chunks SET created_at = now() - interval '2 days', "
        "valid_from = now() - interval '2 days'"
    )
    searcher = MemorySearcher(HashingEmbedder(), NoGraph(), SETTINGS)

    delete_document(session, doc.document_id, reason="ticket 3", actor="t")

    now = searcher.search(session, "refunds", ASHA, actor="t", chunks_k=3)
    then = searcher.search(
        session, "refunds", ASHA, actor="t", chunks_k=3, as_of=datetime.now(UTC) - timedelta(days=1)
    )
    assert now.chunks == []
    assert then.chunks is not None
    assert [h.chunk.text for h in then.chunks] == ["Refunds take 14 days."]


def test_a_dry_run_changes_nothing(conn, session):
    doc, pune, mumbai, _ = _taught(session)
    entries = conn.execute("SELECT count(*) FROM audit_log").fetchone()

    receipt = delete_document(session, doc.document_id, reason="x", actor="t", dry_run=True)

    assert receipt is not None and receipt.dry_run and receipt.memories_reverted == [mumbai]
    assert receipt.audit_seq is None
    assert memory(session, mumbai).status != "reverted"
    assert memory(session, pune).status == "superseded"
    assert conn.execute("SELECT status FROM documents").fetchone() == ("active",)
    assert conn.execute("SELECT count(*) FROM audit_log").fetchone() == entries


def test_reverting_a_document_hides_its_chunks_even_in_the_past(conn, session):
    doc, pune, mumbai, _ = _taught(session)
    searcher = MemorySearcher(HashingEmbedder(), NoGraph(), SETTINGS)

    report = revert_documents(
        session,
        "asha",
        RevertCriteria(document_ids=[doc.document_id]),
        reason="poisoned",
        actor="t",
        dry_run=False,
    )

    assert report.reverted == [mumbai] and report.restored == [pune]
    for as_of in (None, datetime.now(UTC) + timedelta(seconds=1)):
        found = searcher.search(session, "mumbai", ASHA, actor="t", chunks_k=3, as_of=as_of)
        assert found.chunks == []
    assert conn.execute("SELECT status FROM documents").fetchone() == ("reverted",)
    [(payload,)] = conn.execute(
        "SELECT payload_json FROM audit_log WHERE action = 'DOC_REVERT'"
    ).fetchall()
    assert payload["reverted"] == 1 and payload["chunks_removed"] == 1


def test_sending_a_deleted_document_again_brings_it_back(session):
    llm = ScriptedLLM(extraction())
    doc = ingest(session, llm, "Refunds take 14 days.")
    delete_document(session, doc.document_id, reason="x", actor="t")
    llm.queue(extraction())

    again = ingest(session, llm, "Refunds take 14 days.")

    assert (again.status, again.document_id, again.version) == ("new_version", doc.document_id, 2)


# --- The API -------------------------------------------------------------------------------


@pytest.fixture
def keyed(conn, monkeypatch):
    monkeypatch.setenv("MEMORY_LAYER_AUTH_REQUIRED", "true")
    get_settings.cache_clear()
    app = create_app()
    use_connection(app, conn)
    app.dependency_overrides[get_embedder] = HashingEmbedder
    app.dependency_overrides[get_document_ingester] = lambda: DocumentIngester(
        HashingEmbedder(), SETTINGS
    )
    session = PostgresSession(conn)

    def key(name, prefix=None):
        role = "agent" if prefix else "admin"
        # These keys erase (disconnect, delete): an agent key must be made to.
        token = create_key(
            session, name=name, role=role, user_prefix=prefix, actor="t", access="erase"
        ).key
        return {"Authorization": f"Bearer {token}"}

    return TestClient(app), key


def test_delete_and_revert_over_the_api(keyed):
    client, key = keyed
    acme, other = key("acme", "acme:"), key("other", "other:")
    body = {"user_id": "acme:asha", "text": "Refunds: 14 days.", "extract_facts": False}
    first = client.post("/documents", json=body, headers=acme).json()["document_id"]
    second = client.post(
        "/documents", json={**body, "text": "Shipping: 2 days."}, headers=acme
    ).json()["document_id"]

    assert (
        client.request(
            "DELETE", f"/documents/{first}", json={"reason": "x"}, headers=other
        ).status_code
        == 404
    )
    deleted = client.request("DELETE", f"/documents/{first}", json={"reason": "x"}, headers=acme)
    assert deleted.status_code == 200 and deleted.json()["chunks_removed"] == 1
    assert (
        client.request(
            "DELETE", f"/documents/{first}", json={"reason": "x"}, headers=acme
        ).status_code
        == 404
    )  # already deleted

    reverted = client.post(
        "/scopes/acme:asha/revert",
        json={"document_ids": [second], "reason": "poisoned"},
        headers=acme,
    )
    assert reverted.status_code == 200 and reverted.json()["chain_head"]
    statuses = {
        d["id"]: d["status"]
        for d in client.get("/documents", params={"user_id": "acme:asha"}, headers=acme).json()
    }
    assert statuses == {first: "deleted", second: "reverted"}

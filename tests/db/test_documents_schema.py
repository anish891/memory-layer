"""The document tables (migration 0025): the database itself refuses a forgotten row
that still holds content, a duplicate version, a second live copy of one source, and a
provenance row that cites a chunk under another id."""

import hashlib

import psycopg
import pytest
from fakes import HashingEmbedder
from seeding import seed

from memory_layer.audit.chain import AuditAction
from memory_layer.audit.log import append_entry, verify_log

_embed = HashingEmbedder()


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def add_document(conn, *, external_id="https://example.com/a", title="Refund policy"):
    (doc_id,) = conn.execute(
        "INSERT INTO documents (user_id, source_type, external_id, title) "
        "VALUES ('asha', 'url', %s, %s) RETURNING id",
        (external_id, title),
    ).fetchone()
    return doc_id


def add_version(conn, doc_id, text="Refunds take 14 days.", version=1):
    (version_id,) = conn.execute(
        "INSERT INTO document_versions (document_id, version, content_hash, text, "
        "extractor, extractor_version) VALUES (%s, %s, %s, %s, 'html', '1') RETURNING id",
        (doc_id, version, _hash(text), text),
    ).fetchone()
    return version_id


def add_chunk(conn, doc_id, version_id, text="Refunds take 14 days.", ordinal=0):
    (chunk_id,) = conn.execute(
        "INSERT INTO chunks (document_version_id, document_id, user_id, ordinal, text, "
        "heading, char_start, char_end, embedding) "
        "VALUES (%s, %s, 'asha', %s, %s, 'Refunds', 0, %s, %s) RETURNING id",
        (version_id, doc_id, ordinal, text, len(text), _embed.embed([text])[0]),
    ).fetchone()
    return chunk_id


@pytest.fixture
def chunk(conn):
    doc_id = add_document(conn)
    version_id = add_version(conn, doc_id)
    return doc_id, version_id, add_chunk(conn, doc_id, version_id)


def refused(conn, statement, params=()):
    with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
        conn.execute(statement, params)


# --- Forgotten rows hold no content ------------------------------------------------------


def test_a_forgotten_chunk_must_lose_text_heading_and_embedding(conn, chunk):
    _, _, chunk_id = chunk
    forget = "UPDATE chunks SET status = 'forgotten', forgotten_at = now(), sensitivity = '{}'"
    refused(conn, forget + ", heading = NULL, embedding = NULL WHERE id = %s", (chunk_id,))
    refused(conn, forget + ", text = NULL, embedding = NULL WHERE id = %s", (chunk_id,))
    refused(conn, forget + ", text = NULL, heading = NULL WHERE id = %s", (chunk_id,))

    conn.execute(
        forget + ", text = NULL, heading = NULL, embedding = NULL WHERE id = %s", (chunk_id,)
    )
    row = conn.execute("SELECT text, text_tsv FROM chunks WHERE id = %s", (chunk_id,)).fetchone()
    assert row == (None, "")  # the keyword index empties itself


def test_a_live_chunk_must_have_text(conn, chunk):
    _, _, chunk_id = chunk
    refused(conn, "UPDATE chunks SET text = NULL WHERE id = %s", (chunk_id,))


def test_forgotten_status_and_time_go_together(conn, chunk):
    doc_id, version_id, chunk_id = chunk
    refused(conn, "UPDATE chunks SET forgotten_at = now() WHERE id = %s", (chunk_id,))
    refused(conn, "UPDATE document_versions SET forgotten_at = now() WHERE id = %s", (version_id,))
    refused(conn, "UPDATE documents SET forgotten_at = now() WHERE id = %s", (doc_id,))


def test_a_forgotten_version_must_lose_its_text_and_hash(conn, chunk):
    _, version_id, _ = chunk
    forget = "UPDATE document_versions SET status = 'forgotten', forgotten_at = now()"
    refused(conn, forget + ", text = NULL WHERE id = %s", (version_id,))
    refused(conn, forget + ", content_hash = NULL WHERE id = %s", (version_id,))

    conn.execute(forget + ", text = NULL, content_hash = NULL WHERE id = %s", (version_id,))


def test_a_live_version_must_have_text_and_hash(conn, chunk):
    _, version_id, _ = chunk
    refused(conn, "UPDATE document_versions SET text = NULL WHERE id = %s", (version_id,))
    refused(conn, "UPDATE document_versions SET content_hash = NULL WHERE id = %s", (version_id,))


def test_a_forgotten_document_must_lose_title_external_id_and_metadata(conn):
    doc_id = add_document(conn)
    conn.execute('UPDATE documents SET metadata = \'{"team": "support"}\' WHERE id = %s', (doc_id,))
    forget = "UPDATE documents SET status = 'forgotten', forgotten_at = now()"
    refused(conn, forget + ", external_id = NULL, metadata = '{}' WHERE id = %s", (doc_id,))
    refused(conn, forget + ", title = NULL, metadata = '{}' WHERE id = %s", (doc_id,))
    refused(conn, forget + ", title = NULL, external_id = NULL WHERE id = %s", (doc_id,))

    conn.execute(
        forget + ", title = NULL, external_id = NULL, metadata = '{}' WHERE id = %s", (doc_id,)
    )


# --- One version per content, one live document per source ------------------------------


def test_a_document_has_one_current_version(conn):
    doc_id = add_document(conn)
    add_version(conn, doc_id, "Refunds take 14 days.", version=1)

    with pytest.raises(psycopg.errors.UniqueViolation), conn.transaction():
        add_version(conn, doc_id, "Refunds take 30 days.", version=2)


def test_content_can_return_to_an_earlier_version(conn):
    """A -> B -> A is three versions (migration 0026): new content is compared with the
    latest version, not with every version there has been."""
    doc_id = add_document(conn)
    for number, text in enumerate(["14 days.", "30 days.", "14 days."], start=1):
        conn.execute(
            "UPDATE document_versions SET status = 'superseded' WHERE document_id = %s",
            (doc_id,),
        )
        add_version(conn, doc_id, text, version=number)

    rows = conn.execute(
        "SELECT version, status FROM document_versions WHERE document_id = %s ORDER BY version",
        (doc_id,),
    ).fetchall()
    assert rows == [(1, "superseded"), (2, "superseded"), (3, "current")]


def test_version_numbers_are_unique_per_document(conn):
    doc_id = add_document(conn)
    add_version(conn, doc_id, "one", version=1)

    with pytest.raises(psycopg.errors.UniqueViolation), conn.transaction():
        add_version(conn, doc_id, "two", version=1)


def test_one_live_document_per_source_in_a_scope(conn):
    first = add_document(conn, external_id="https://example.com/a")

    with pytest.raises(psycopg.errors.UniqueViolation), conn.transaction():
        add_document(conn, external_id="https://example.com/a")
    # Another user's copy of the same source is theirs.
    conn.execute(
        "INSERT INTO documents (user_id, source_type, external_id) "
        "VALUES ('ravi', 'url', 'https://example.com/a')"
    )

    conn.execute(
        "UPDATE documents SET status = 'forgotten', forgotten_at = now(), title = NULL, "
        "external_id = NULL WHERE id = %s",
        (first,),
    )
    add_document(conn, external_id="https://example.com/a")  # ingestible again


def test_documents_and_chunks_need_a_scope(conn, chunk):
    doc_id, _, chunk_id = chunk
    refused(conn, "UPDATE documents SET user_id = NULL WHERE id = %s", (doc_id,))
    refused(conn, "UPDATE chunks SET user_id = NULL WHERE id = %s", (chunk_id,))


def test_a_chunk_span_cannot_run_backwards(conn, chunk):
    _, _, chunk_id = chunk
    refused(conn, "UPDATE chunks SET char_start = 10, char_end = 5 WHERE id = %s", (chunk_id,))


# --- Provenance cites a chunk under its own id ------------------------------------------


def _provenance(conn, memory_id, source, chunk_id):
    conn.execute(
        "INSERT INTO provenance (memory_id, source_message_id, chunk_id, source_excerpt, "
        "extractor_model, prompt_version, relation, trust) "
        "VALUES (%s, %s, %s, 'Refunds take 14 days.', 't', 't', 'NEW', 'external')",
        (memory_id, source, chunk_id),
    )


def test_provenance_from_a_chunk_names_it_as_its_source(conn, chunk):
    _, _, chunk_id = chunk
    memory_id = seed(conn, "Refunds take 14 days.")

    refused(
        conn,
        "INSERT INTO provenance (memory_id, source_message_id, chunk_id, extractor_model, "
        "prompt_version) VALUES (%s, 'm1', %s, 't', 't')",
        (memory_id, chunk_id),
    )
    _provenance(conn, memory_id, f"chunk:{chunk_id}", chunk_id)


# --- Audit actions ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "action",
    [
        AuditAction.DOC_ADD,
        AuditAction.DOC_VERSION,
        AuditAction.DOC_DELETE,
        AuditAction.DOC_REVERT,
        AuditAction.CONNECTOR_CREATE,
        AuditAction.CONNECTOR_UPDATE,
        AuditAction.CONNECTOR_DISCONNECT,
        AuditAction.SYNC_RUN,
    ],
)
def test_document_and_connector_actions_are_accepted_and_chain(conn, session, action):
    append_entry(session, action=action, actor="test", user_id="asha", payload={"documents": 1})

    assert verify_log(session).ok
    assert conn.execute("SELECT action FROM audit_log").fetchall() == [(str(action),)]

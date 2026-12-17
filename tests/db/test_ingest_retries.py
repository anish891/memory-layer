"""Retried and concurrent ingests don't repeat paid LLM work (BE-005): document chunks
are claimed before they're read, and an add sent again with the same Idempotency-Key
gets the first answer."""

import pytest
from fakes import HashingEmbedder, ScriptedLLM
from test_documents_facts import ASHA, SETTINGS, extraction, fact, ingest
from test_screening_gaps import NEW, bearer, client, llm  # noqa: F401  (fixtures)

from memory_layer.config import Settings
from memory_layer.llm.client import LLMError
from memory_layer.memory.documents import CLAIM_SECONDS, DocumentIngester, DocumentInput
from memory_layer.memory.forget import forget_user
from memory_layer.memory.graph import NoGraph
from memory_layer.memory.retention import run_expiry
from memory_layer.storage.postgres import PostgresSession

POLICY = "\n\n".join(
    f"# Part {i}\nRule {i}: orders of type {i} ship in {i} days." for i in range(6)
)


def stored_version(session, conn):
    """Store the policy's chunks without reading them for facts."""
    DocumentIngester(HashingEmbedder(), SETTINGS).ingest(
        session, ASHA, DocumentInput(text=POLICY), source_type="text", actor="t"
    )
    return conn.execute("SELECT id FROM document_versions").fetchone()[0]


# --- Chunk claims -----------------------------------------------------------------------


def test_two_ingests_never_claim_the_same_chunk(conn, session):
    version = stored_version(session, conn)
    total = conn.execute("SELECT count(*) FROM chunks WHERE status = 'active'").fetchone()[0]
    assert total >= 4

    first = session.documents.chunks_to_extract(version, 2, stale_seconds=CLAIM_SECONDS)
    second = session.documents.chunks_to_extract(version, 100, stale_seconds=CLAIM_SECONDS)

    assert len(first) == 2 and len(second) == total - 2
    assert not {c["id"] for c in first} & {c["id"] for c in second}
    assert session.documents.chunks_to_extract(version, 100, stale_seconds=CLAIM_SECONDS) == []


def test_a_claim_left_by_a_dead_ingest_is_taken_again(conn, session):
    version = stored_version(session, conn)
    claimed = session.documents.chunks_to_extract(version, 100, stale_seconds=CLAIM_SECONDS)
    conn.execute("UPDATE chunks SET extraction_claimed_at = now() - interval '1 hour'")

    again = session.documents.chunks_to_extract(version, 100, stale_seconds=CLAIM_SECONDS)

    assert [c["id"] for c in again] == [c["id"] for c in claimed]


def test_chunks_an_ingest_could_not_read_are_free_for_the_next_one(conn, session):
    class Down(ScriptedLLM):
        def generate(self, *, system, user, schema):
            raise LLMError("the model is unavailable")

    failed = ingest(session, Down(), text=POLICY)
    assert failed.facts.failed  # nothing was read
    assert conn.execute(
        "SELECT count(*) FROM chunks WHERE extraction_claimed_at IS NOT NULL"
    ).fetchone() == (0,)

    working = ScriptedLLM(*[extraction() for _ in range(10)])
    ingest(session, working, text=POLICY)

    assert working.calls  # the retry read them, at once, not 15 minutes later
    assert conn.execute(
        "SELECT count(*) FROM chunks WHERE status = 'active' AND facts_extracted_at IS NULL"
    ).fetchone() == (0,)


# --- Idempotency-Key on POST /memories/add ---------------------------------------------


@pytest.fixture
def keys(conn):
    """API keys made once per test (names are unique)."""
    made = {}

    def get(name):
        if name not in made:
            made[name] = bearer(conn, name)
        return made[name]

    return get


def add(client, keys, key, text="I moved to Pune.", who="ops"):  # noqa: F811
    headers = keys(who) | ({"Idempotency-Key": key} if key else {})
    return client.post(
        "/memories/add",
        json={"user_id": "asha", "messages": [{"id": "m1", "role": "user", "content": text}]},
        headers=headers,
    )


def scripted(llm, text="User lives in Pune."):  # noqa: F811
    llm.queue(extraction(fact(text, "m1")), NEW)


def test_a_retried_add_gets_the_first_answer_without_extracting_again(client, conn, llm, keys):  # noqa: F811
    scripted(llm)
    first = add(client, keys, "add-1")
    calls = len(llm.calls)

    again = add(client, keys, "add-1")

    assert first.status_code == again.status_code == 200
    assert again.json() == first.json()
    assert again.headers["idempotent-replayed"] == "true"
    assert len(llm.calls) == calls  # no second extraction
    assert "idempotent-replayed" not in first.headers


def test_the_same_key_with_another_body_is_refused(client, conn, llm, keys):  # noqa: F811
    scripted(llm)
    add(client, keys, "add-1")

    other = add(client, keys, "add-1", text="I moved to Goa.")

    assert other.status_code == 422


def test_a_retry_while_the_first_is_still_running_is_409(client, conn, llm, keys):  # noqa: F811
    scripted(llm)
    assert add(client, keys, "add-2").status_code == 200
    # Make it look as if that first request were still mid-way.
    conn.execute(
        "UPDATE idempotent_requests SET status = 'running', response = NULL WHERE key = 'add-2'"
    )

    assert add(client, keys, "add-2").status_code == 409

    # Once the row is older than any add could run, its process is gone: a retry runs.
    conn.execute(
        "UPDATE idempotent_requests SET created_at = now() - interval '1 hour' WHERE key = 'add-2'"
    )
    scripted(llm)
    assert add(client, keys, "add-2").status_code == 200


def test_a_failed_add_can_be_retried_with_the_same_key(client, conn, llm, keys):  # noqa: F811
    def unavailable(**_):
        raise LLMError("the model is unavailable")

    llm.generate = unavailable
    failing = add(client, keys, "add-3")
    assert failing.status_code == 502
    del llm.generate  # back to the scripted answers
    assert conn.execute(
        "SELECT count(*) FROM idempotent_requests WHERE key = 'add-3'"
    ).fetchone() == (0,)

    scripted(llm)
    assert add(client, keys, "add-3").status_code == 200


def test_one_keys_answer_is_not_given_to_another_key(client, conn, llm, keys):  # noqa: F811
    scripted(llm)
    add(client, keys, "shared", who="ops")
    scripted(llm, "User lives in Pune now.")
    calls = len(llm.calls)

    other = add(client, keys, "shared", who="ops-2")

    assert other.status_code == 200 and "idempotent-replayed" not in other.headers
    assert len(llm.calls) > calls


def test_forget_and_expiry_remove_kept_answers(client, conn, llm, keys):  # noqa: F811
    scripted(llm)
    add(client, keys, "add-4")
    session = PostgresSession(conn)
    forget_user(session, "asha", reason="ticket", actor="ops")
    assert conn.execute("SELECT count(*) FROM idempotent_requests").fetchone() == (0,)

    conn.execute(
        "INSERT INTO idempotent_requests (caller, key, user_id, request_hash, status, created_at)"
        " VALUES ('ops', 'old', 'ravi', 'h', 'done', now() - interval '25 hours'),"
        "        ('ops', 'new', 'ravi', 'h', 'done', now())"
    )
    run = run_expiry(session, settings=Settings(_env_file=None), graph=NoGraph(), actor="t")

    assert run.answers == 1
    left = conn.execute("SELECT key FROM idempotent_requests").fetchall()
    assert left == [("new",)]

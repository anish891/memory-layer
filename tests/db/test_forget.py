"""Forgetting a user: what is erased, what is kept, and what the receipt proves."""

import psycopg
import pytest
from fakes import HashingEmbedder, ScriptedLLM, use_connection
from fastapi.testclient import TestClient
from seeding import ASHA

from memory_layer.audit.chain import Anchor
from memory_layer.audit.log import verify_log
from memory_layer.config import Settings
from memory_layer.main import create_app
from memory_layer.memory.forget import forget_user
from memory_layer.memory.graph import NoGraph
from memory_layer.memory.inspect import explain, history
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
from memory_layer.storage.postgres import PostgresSession

SECRETS = ["Pune", "Bengaluru", "Bruno"]


@pytest.fixture
def llm():
    return ScriptedLLM()


@pytest.fixture
def writer(llm):
    return MemoryWriter(llm, HashingEmbedder(), Settings(_env_file=None))


def say(conn, writer, llm, text, msg, *, scope=ASHA, relation=None, target=None):
    session = PostgresSession(conn)
    llm.queue(Extraction(facts=[ExtractedFact(text=text, confidence=0.9, source_message_id=msg)]))
    if relation:
        llm.queue(
            Classification(relation=relation, target_memory_id=target, reason=f"about {text}")
        )
    messages = [Message(id=msg, role="user", content=f"I said: {text}")]
    return writer.add(session, messages, scope, actor="test").changes[0].memory_id


@pytest.fixture
def asha_memories(conn, writer, llm):
    pune = say(conn, writer, llm, "User lives in Pune.", "m1")
    bengaluru = say(
        conn,
        writer,
        llm,
        "User lives in Bengaluru.",
        "m2",
        relation=Relation.CONTRADICTS,
        target=pune,
    )
    say(conn, writer, llm, "User has a beagle named Bruno.", "m3", relation=Relation.NEW)
    return pune, bengaluru


def forget(conn, user_id="asha", reason="ticket 42"):
    session = PostgresSession(conn)
    return forget_user(session, user_id, reason=reason, actor="test")


# --- What is erased ------------------------------------------------------------------


def test_every_trace_of_content_is_erased(conn, asha_memories):
    forget(conn)

    leftovers = conn.execute(
        """
        SELECT concat_ws(' ', text, array_to_string(entities, ' ')) FROM memories
        UNION ALL
        SELECT concat_ws(' ', source_excerpt, relation_reason) FROM provenance
        UNION ALL
        SELECT concat_ws(' ', reason, payload_json::text) FROM audit_log
        """
    ).fetchall()
    dumped = " ".join(row[0] for row in leftovers)
    for secret in SECRETS:
        assert secret not in dumped


def test_memories_become_tombstones(conn, asha_memories):
    forget(conn)

    rows = conn.execute(
        "SELECT status, text, embedding, forgotten_at, valid_to FROM memories"
    ).fetchall()
    assert len(rows) == 3  # nothing deleted
    for status, text, embedding, forgotten_at, valid_to in rows:
        assert (status, text, embedding) == ("forgotten", None, None)
        assert forgotten_at is not None and valid_to is not None


def test_provenance_keeps_which_message_but_not_what_it_said(conn, asha_memories):
    forget(conn)

    rows = conn.execute(
        "SELECT source_message_id, source_excerpt, relation_reason FROM provenance ORDER BY id"
    ).fetchall()
    assert rows == [("m1", None, None), ("m2", None, None), ("m3", None, None)]


def test_other_users_are_untouched(conn, writer, llm, asha_memories):
    ravi = say(conn, writer, llm, "User lives in Chennai.", "r1", scope=Scope(user_id="ravi"))

    forget(conn, "asha")

    status, text = conn.execute(
        "SELECT status, text FROM memories WHERE id = %s", (ravi,)
    ).fetchone()
    assert (status, text) == ("active", "User lives in Chennai.")


def test_database_refuses_a_half_done_forget(conn, asha_memories):
    pune, _ = asha_memories

    with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
        conn.execute(
            "UPDATE memories SET status = 'forgotten', forgotten_at = now() WHERE id = %s",
            (pune,),
        )


# --- What still works afterwards -----------------------------------------------------


def test_forgotten_memories_are_unsearchable(conn, asha_memories, session):
    forget(conn)
    searcher = MemorySearcher(HashingEmbedder(), NoGraph(), Settings(_env_file=None))

    result = searcher.search(
        session, "where does user live", ASHA, include_history=True, actor="test"
    )

    assert result.hits == []


def test_explain_and_history_show_the_tombstone(conn, asha_memories, session):
    pune, bengaluru = asha_memories
    forget(conn)

    explained = explain(session, bengaluru)
    assert explained.memory.status == "forgotten"
    assert explained.memory.text is None
    assert explained.sources[0].source_excerpt is None
    assert explained.conflicts[0].text is None

    actions = [e.action for e in history(session, pune).audit]
    assert actions[-2:] == ["FORGET", "FORGET"]


def test_user_can_be_remembered_again_after_forgetting(conn, writer, llm, asha_memories):
    forget(conn)

    change = say(conn, writer, llm, "User lives in Pune.", "m9")

    assert conn.execute("SELECT status FROM memories WHERE id = %s", (change,)).fetchone()[0] == (
        "active"
    )


# --- The receipt ---------------------------------------------------------------------


def test_receipt_describes_what_happened(conn, asha_memories, session):
    receipt = forget(conn, reason="ticket 42")

    assert receipt.user_id == "asha"
    assert receipt.memories_forgotten == 3
    assert receipt.reason == "ticket 42"
    report = verify_log(session)
    assert report.ok
    assert receipt.chain_head == report.head_hash
    assert receipt.audit_seq == report.entries_checked


def test_audit_log_has_one_entry_per_memory_plus_a_summary(conn, asha_memories):
    receipt = forget(conn)

    rows = conn.execute(
        "SELECT memory_id, payload_json FROM audit_log WHERE action = 'FORGET' ORDER BY seq"
    ).fetchall()
    assert len(rows) == 4
    assert all(r[1]["receipt_id"] == str(receipt.receipt_id) for r in rows)
    summary_memory_id, summary = rows[-1]
    assert summary_memory_id is None
    assert summary["memories_forgotten"] == 3


def test_forgetting_twice_records_an_empty_second_receipt(conn, asha_memories):
    first, second = forget(conn), forget(conn)

    assert (first.memories_forgotten, second.memories_forgotten) == (3, 0)
    assert second.audit_seq == first.audit_seq + 1


def test_receipt_detects_a_log_cut_short_after_it(conn, asha_memories, session):
    receipt = forget(conn)
    anchor = Anchor(seq=receipt.audit_seq, hash=receipt.chain_head)
    assert verify_log(session, anchor).ok

    # Someone deletes the end of the log, including the forget record.
    conn.execute("ALTER TABLE audit_log DISABLE TRIGGER audit_log_append_only")
    conn.execute("DELETE FROM audit_log WHERE seq >= %s", (receipt.audit_seq - 1,))

    report = verify_log(session, anchor)
    assert report.first_break is None  # the chain alone can't tell
    assert not report.ok
    assert not report.anchor.found


# --- HTTP ----------------------------------------------------------------------------


@pytest.fixture
def client(conn):
    app = create_app()
    use_connection(app, conn)
    return TestClient(app)


def test_forget_endpoint_returns_a_receipt_that_verifies(client, asha_memories):
    receipt = client.post("/scopes/asha/forget", json={"reason": "ticket 42"}).json()

    assert receipt["memories_forgotten"] == 3
    report = client.get(
        "/audit/verify",
        params={"anchor_seq": receipt["audit_seq"], "anchor_hash": receipt["chain_head"]},
    ).json()
    assert report["ok"] is True
    assert report["anchor"] == {"seq": receipt["audit_seq"], "found": True, "matches": True}


def test_forget_needs_a_reason(client):
    assert client.post("/scopes/asha/forget", json={"reason": ""}).status_code == 422


def test_verify_rejects_half_an_anchor(client):
    assert client.get("/audit/verify", params={"anchor_seq": 1}).status_code == 422

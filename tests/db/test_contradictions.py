"""Contradictions between facts of equal confidence: on_contradiction 'replace' lets the
newer fact win, and confirming one side of a conflict settles it."""

from datetime import UTC, datetime, timedelta

import pytest
from fakes import HashingEmbedder, ScriptedLLM, use_connection
from fastapi.testclient import TestClient

from memory_layer.config import Settings
from memory_layer.main import create_app
from memory_layer.memory import gating
from memory_layer.memory.graph import NoGraph
from memory_layer.memory.models import (
    Classification,
    ClassificationV3,
    ClientFact,
    Relation,
    Scope,
)
from memory_layer.memory.search import MemorySearcher
from memory_layer.memory.write import MemoryWriter
from memory_layer.routes.memories import get_embedder, get_memory_writer
from memory_layer.storage.postgres import PostgresSession

CALLER = Scope(user_id="caller_1")
PUNE = "Caller's address is 12 MG Road, Pune, pincode 411001."
MUMBAI = "Caller has moved; new address is 7 Hill Road, Bandra, Mumbai, pincode 400050."


@pytest.fixture
def llm():
    return ScriptedLLM()


@pytest.fixture
def writer(llm):
    return MemoryWriter(llm, HashingEmbedder(), Settings(_env_file=None))


def send(conn, writer, text, *, msg, contradicts=None, **options):
    session = PostgresSession(conn)
    if contradicts:
        writer._llm.queue(
            Classification(
                relation=Relation.CONTRADICTS, target_memory_id=contradicts, reason="moved"
            )
        )
    fact = ClientFact(text=text, confidence=0.9, source_message_id=msg, **options)
    return writer.add_facts(session, [fact], CALLER, actor="test").changes[0]


def status(conn, memory_id):
    session = PostgresSession(conn)
    return session.memories.get_memory(memory_id).status


@pytest.fixture
def conflict(conn, writer):
    """The reported case: equal confidences, default handling, so both conflict."""
    pune = send(conn, writer, PUNE, msg="call_1:t1").memory_id
    mumbai = send(conn, writer, MUMBAI, msg="call_2:t1", contradicts=pune).memory_id
    return pune, mumbai


def test_equal_confidences_conflict_by_default(conn, conflict):
    pune, mumbai = conflict

    assert (status(conn, pune), status(conn, mumbai)) == ("conflicted", "conflicted")


def test_replace_lets_the_newer_fact_win(conn, writer):
    pune = send(conn, writer, PUNE, msg="call_1:t1").memory_id

    mumbai = send(
        conn, writer, MUMBAI, msg="call_2:t1", contradicts=pune, on_contradiction="replace"
    )

    assert mumbai.status == "active"
    assert mumbai.previous_memory_id == pune
    assert status(conn, pune) == "superseded"
    [(payload,)] = conn.execute(
        "SELECT payload_json FROM audit_log WHERE memory_id = %s AND action = 'ADD'",
        (mumbai.memory_id,),
    ).fetchall()
    assert payload["on_contradiction"] == "replace"
    actions = conn.execute(
        "SELECT action FROM audit_log WHERE memory_id = %s ORDER BY seq", (pune,)
    ).fetchall()
    assert ("SUPERSEDE",) in actions


def test_replace_still_holds_an_unconfirmed_fact(conn, writer):
    pune = send(conn, writer, PUNE, msg="call_1:t1").memory_id

    mumbai = send(
        conn,
        writer,
        MUMBAI,
        msg="call_2:t1",
        contradicts=pune,
        on_contradiction="replace",
        status="unconfirmed",
    )

    assert mumbai.status == "unconfirmed"
    assert status(conn, pune) == "active"


def test_confirming_the_newer_side_settles_the_conflict(conn, conflict, session):
    pune, mumbai = conflict

    confirmation = gating.confirm(session, mumbai, actor="test")

    assert confirmation.superseded == pune
    assert (status(conn, mumbai), status(conn, pune)) == ("active", "superseded")


def test_confirming_the_older_side_brings_it_back(conn, conflict, session):
    pune, mumbai = conflict

    confirmation = gating.confirm(session, pune, actor="test")

    assert confirmation.superseded == mumbai
    memory = session.memories.get_memory(pune)
    assert (memory.status, memory.valid_to) == ("active", None)
    # The newer fact was wrong, so it's rejected rather than merely outdated.
    assert status(conn, mumbai) == "rejected"
    (reason,) = conn.execute(
        "SELECT reason FROM audit_log WHERE memory_id = %s AND action = 'REJECT'",
        (mumbai,),
    ).fetchone()
    assert reason == "conflict settled: the other memory was confirmed"


def test_a_conflict_already_settled_cannot_be_confirmed_again(conn, writer, conflict, session):
    pune, mumbai = conflict
    # A later plain statement replaces the current side, settling the conflict.
    send(
        conn,
        writer,
        "Caller now lives in Thane.",
        msg="call_3:t1",
        contradicts=mumbai,
        on_contradiction="replace",
    )

    with pytest.raises(gating.NotUnconfirmed, match="already settled"):
        gating.confirm(session, pune, actor="test")
    assert status(conn, pune) == "conflicted"


def test_an_active_memory_still_cannot_be_confirmed(conn, writer, session):
    pune = send(conn, writer, PUNE, msg="call_1:t1").memory_id

    with pytest.raises(gating.NotUnconfirmed):
        gating.confirm(session, pune, actor="test")


def test_the_api_takes_on_contradiction_and_confirms_a_conflict(conn, writer, conflict):
    pune, mumbai = conflict
    app = create_app()
    use_connection(app, conn)
    app.dependency_overrides[get_embedder] = HashingEmbedder
    app.dependency_overrides[get_memory_writer] = lambda: writer
    client = TestClient(app)

    response = client.post(f"/memories/{mumbai}/confirm", json={})

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "active"
    assert status(conn, pune) == "superseded"
    bad = client.post(
        "/memories/add",
        json={
            "user_id": "caller_1",
            "facts": [
                {
                    "text": MUMBAI,
                    "confidence": 0.9,
                    "source_message_id": "x",
                    "on_contradiction": "overwrite",
                }
            ],
        },
    )
    assert bad.status_code == 422


def test_an_update_replaces_the_old_fact_at_equal_confidence(conn, writer, llm):
    pune = send(conn, writer, PUNE, msg="call_1:t1").memory_id
    llm.queue(
        ClassificationV3(
            relation=Relation.CONTRADICTS, target_memory_id=pune, reason="moved", update=True
        )
    )

    mumbai = send(conn, writer, MUMBAI, msg="call_2:t1")

    assert mumbai.status == "active"
    assert status(conn, pune) == "superseded"
    (payload,) = conn.execute(
        "SELECT payload_json FROM audit_log WHERE memory_id = %s AND action = 'ADD'",
        (mumbai.memory_id,),
    ).fetchone()
    assert payload["update"] is True


def test_an_unconfirmed_update_is_still_held(conn, writer, llm):
    pune = send(conn, writer, PUNE, msg="call_1:t1").memory_id
    llm.queue(
        ClassificationV3(
            relation=Relation.CONTRADICTS, target_memory_id=pune, reason="moved", update=True
        )
    )

    mumbai = send(conn, writer, MUMBAI, msg="call_2:t1", status="unconfirmed")

    assert mumbai.status == "unconfirmed"
    assert status(conn, pune) == "active"


def test_the_older_comparison_prompt_has_no_updates(conn, llm):
    pinned = MemoryWriter(
        llm, HashingEmbedder(), Settings(_env_file=None), classify_version="classify-v2"
    )
    pune = send(conn, pinned, PUNE, msg="call_1:t1").memory_id

    mumbai = send(conn, pinned, MUMBAI, msg="call_2:t1", contradicts=pune)

    assert mumbai.status == "conflicted"
    assert llm.calls[-1][0] is Classification


# --- what as_of shows after a conflict is settled --------------------------------------


def days_ago(days):
    return datetime.now(UTC) - timedelta(days=days)


@pytest.fixture
def old_conflict(conn, conflict):
    """Pune said 30 days ago, contradicted by Mumbai 10 days ago, settled today."""
    pune, mumbai = conflict
    conn.execute(
        "UPDATE memories SET created_at = %(t)s, valid_from = %(t)s WHERE id = %(id)s",
        {"t": days_ago(30), "id": pune},
    )
    conn.execute(
        "UPDATE memories SET created_at = %(t)s, valid_from = %(t)s WHERE id = %(id)s",
        {"t": days_ago(10), "id": mumbai},
    )
    conn.execute("UPDATE memories SET valid_to = %s WHERE id = %s", (days_ago(10), pune))
    return pune, mumbai


def believed(conn, days):
    session = PostgresSession(conn)
    searcher = MemorySearcher(HashingEmbedder(), NoGraph(), Settings(_env_file=None))
    result = searcher.search(session, "caller address", CALLER, actor="test", as_of=days_ago(days))
    return {hit.memory.id for hit in result.hits}


def test_confirming_the_newer_side_keeps_the_conflicts_dates(conn, old_conflict, session):
    pune, mumbai = old_conflict

    gating.confirm(session, mumbai, actor="test")

    assert believed(conn, 20) == {pune}
    assert believed(conn, 5) == {mumbai}  # during the conflict, as it was shown then


def test_confirming_the_older_side_leaves_the_wrong_fact_out(conn, old_conflict, session):
    pune, _ = old_conflict

    gating.confirm(session, pune, actor="test")

    assert believed(conn, 20) == {pune}
    assert believed(conn, 5) == {pune}

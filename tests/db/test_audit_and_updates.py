"""Audit actions with user ids, app events, metadata patches and expiry."""

from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from fakes import FakeGraph, HashingEmbedder, use_connection
from fastapi.testclient import TestClient

from memory_layer.audit.log import append_entry, entries_for_user, verify_log
from memory_layer.main import create_app
from memory_layer.memory import gating, updates
from memory_layer.memory.inspect import explain
from memory_layer.memory.models import Scope
from memory_layer.storage.postgres import PostgresSession

CALLER = Scope(user_id="caller-1")
_embed = HashingEmbedder()


def put(conn, text, *, status="active", metadata=None, expires_at=None):
    session = PostgresSession(conn)
    return session.memories.insert_memory(
        scope=CALLER,
        text=text,
        entities=[],
        embedding=_embed.embed([text])[0],
        confidence=0.9,
        status=status,
        metadata=metadata,
        expires_at=expires_at,
    )


def actions(conn):
    return [r[0] for r in conn.execute("SELECT action FROM audit_log ORDER BY seq")]


# --- Audit log ------------------------------------------------------------------------


def test_old_and_new_entries_verify_together(conn, session):
    append_entry(session, action="ADD", actor="before user_id existed")
    append_entry(session, action="ADD", actor="after", user_id="caller-1")

    assert verify_log(session).ok


def test_tampering_with_user_id_is_detected(conn, session):
    append_entry(session, action="ADD", actor="t", user_id="caller-1")
    conn.execute("ALTER TABLE audit_log DISABLE TRIGGER audit_log_append_only")
    conn.execute("UPDATE audit_log SET user_id = 'someone-else'")

    assert not verify_log(session).ok


def test_confirm_records_the_confirming_message_and_a_confirm_action(conn, session):
    memory_id = put(conn, "User lives in Andheri.", status="unconfirmed")

    gating.confirm(
        session,
        memory_id,
        actor="voice-agent",
        source_message_id="call_7:t9",
        source_excerpt="haan, Andheri",
    )

    sources = explain(session, memory_id).sources
    assert [(s.source_message_id, s.relation) for s in sources] == [("call_7:t9", "CONFIRMS")]
    [entry] = entries_for_user(session, "caller-1")
    assert (entry.action, entry.actor, entry.payload["source_message_id"]) == (
        "CONFIRM",
        "voice-agent",
        "call_7:t9",
    )


def test_reject_writes_a_reject_action(conn, session):
    memory_id = put(conn, "User lives in Andheri.", status="unconfirmed")

    gating.reject(session, memory_id, actor="voice-agent")

    assert actions(conn) == ["REJECT"]


def test_database_refuses_made_up_actions(conn, session):
    with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
        append_entry(session, action="CONSENT", actor="t")  # app events need APP_


# --- Patch and expiry -----------------------------------------------------------------


def test_patch_merges_metadata_and_removes_null_keys(conn, session):
    memory_id = put(conn, "Fan noise.", metadata={"status": "open", "area": "bedroom"})

    patched = updates.patch(
        session, memory_id, actor="t", metadata={"status": "resolved", "area": None}
    )

    assert patched.metadata == {"status": "resolved"}
    payload = conn.execute("SELECT payload_json FROM audit_log").fetchone()[0]
    assert payload == {"metadata_keys": ["area", "status"], "expires_at_changed": False}


def test_patch_sets_and_clears_expiry(conn, session):
    memory_id = put(conn, "User is travelling.")
    later = datetime.now(UTC) + timedelta(days=1)

    assert (
        updates.patch(session, memory_id, actor="t", set_expiry=True, expires_at=later).expires_at
        is not None
    )
    assert (
        updates.patch(session, memory_id, actor="t", set_expiry=True, expires_at=None).expires_at
        is None
    )


def test_forgotten_memories_cannot_be_patched(conn, session):
    memory_id = put(conn, "User likes tea.")
    session.memories.forget_user_memories("caller-1")

    with pytest.raises(updates.NotPatchable):
        updates.patch(session, memory_id, actor="t", metadata={"x": 1})


def test_expiry_tombstones_only_what_is_due(conn, session):
    past = datetime.now(UTC) - timedelta(minutes=1)
    future = datetime.now(UTC) + timedelta(days=1)
    due = put(conn, "Trip this week.", metadata={"trip": "goa"}, expires_at=past)
    kept = put(conn, "Trip next month.", expires_at=future)
    graph = FakeGraph()

    expired = updates.expire(session, actor="expiry-job", graph=graph)

    assert expired == [due]
    gone = session.memories.get_memory(due)
    assert (gone.status, gone.text, gone.metadata) == ("forgotten", None, {})
    assert session.memories.get_memory(kept).status == "active"
    assert graph.dropped == [due]
    [entry] = entries_for_user(session, "caller-1", action="EXPIRE")
    assert entry.memory_id == due


# --- HTTP -----------------------------------------------------------------------------


@pytest.fixture
def client(conn):
    app = create_app()
    use_connection(app, conn)
    return TestClient(app)


def test_app_events_join_the_chain_and_can_be_listed(client, conn):
    response = client.post(
        "/audit/events",
        json={
            "action": "APP_CONSENT",
            "actor": "supportbot",
            "user_id": "caller-1",
            "payload": {"call_id": "call_7", "granted": True},
        },
    )

    assert response.status_code == 200
    assert response.json()["action"] == "APP_CONSENT"
    assert client.get("/audit/verify").json()["ok"] is True
    listed = client.get(
        "/audit/entries", params={"user_id": "caller-1", "action": "APP_CONSENT"}
    ).json()
    assert [e["payload"]["call_id"] for e in listed] == ["call_7"]


def test_changes_since_a_seq_without_reads_and_a_check_since_a_head(client):
    def event(action):
        body = {"action": action, "actor": "a", "user_id": "caller-1"}
        return client.post("/audit/events", json=body).json()["seq"]

    first = event("APP_CONSENT")
    full = client.get("/audit/verify").json()
    event("APP_ACCESS_LIKE")
    later = event("APP_REDACTED")

    listed = client.get(
        "/audit/entries",
        params={"user_id": "caller-1", "after_seq": first, "exclude_action": "APP_ACCESS_LIKE"},
    ).json()
    assert [e["seq"] for e in listed] == [later]

    since = client.get(
        "/audit/verify", params={"since_seq": full["head_seq"], "since_hash": full["head_hash"]}
    ).json()
    assert since["ok"] and since["entries_checked"] == 2 and since["head_seq"] == later
    wrong = client.get(
        "/audit/verify", params={"since_seq": full["head_seq"], "since_hash": "0" * 64}
    )
    assert wrong.json()["ok"] is False
    assert client.get("/audit/verify", params={"since_seq": 1}).status_code == 422


@pytest.mark.parametrize("action", ["CONSENT", "FORGET", "app_consent", "APP_"])
def test_app_events_need_an_app_prefixed_name(client, action):
    body = {"action": action, "actor": "supportbot"}
    assert client.post("/audit/events", json=body).status_code == 422


def test_app_event_payload_size_is_limited(client):
    body = {"action": "APP_X", "actor": "a", "payload": {"blob": "x" * 9000}}
    assert client.post("/audit/events", json=body).status_code == 422


def test_patch_endpoint(client, conn):
    memory_id = put(conn, "Fan noise.", metadata={"status": "open"})

    ok = client.patch(
        f"/memories/{memory_id}", json={"metadata": {"status": "resolved"}, "actor": "supportbot"}
    )
    empty = client.patch(f"/memories/{memory_id}", json={})
    missing = client.patch(
        "/memories/00000000-0000-0000-0000-000000000000", json={"metadata": {"a": 1}}
    )

    assert ok.status_code == 200 and ok.json()["metadata"] == {"status": "resolved"}
    assert empty.status_code == 422
    assert missing.status_code == 404


def test_confirm_endpoint_takes_the_confirming_message(client, conn, session):
    memory_id = put(conn, "User lives in Andheri.", status="unconfirmed")

    response = client.post(
        f"/memories/{memory_id}/confirm",
        json={"source_message_id": "call_7:t9", "actor": "supportbot"},
    )

    assert response.status_code == 200
    assert explain(session, memory_id).sources[0].relation == "CONFIRMS"

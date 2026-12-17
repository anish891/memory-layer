"""Forgetting what a session stored with no user id (LEGAL-003): no user's forget
reaches those rows. POST /sessions/{session_id}/forget, and its replay after a restore."""

import pytest
from fakes import HashingEmbedder
from seeding import seed
from test_screening_gaps import bearer, client, llm  # noqa: F401  (fixtures)

from memory_layer.audit.log import verify_log
from memory_layer.config import Settings
from memory_layer.memory.connectors import create_connector
from memory_layer.memory.documents import DocumentIngester, DocumentInput
from memory_layer.memory.forget import SessionForgetReceipt, forget_session
from memory_layer.memory.models import Message, Scope
from memory_layer.memory.reforget import forget_ledger, parse_receipt, replay

ANONYMOUS = Scope(session_id="call-7")
BOT_ONLY = Scope(agent_id="ivr", session_id="call-7")
IDENTIFIED = Scope(user_id="asha", session_id="call-7")
OTHER_CALL = Scope(session_id="call-8")
_embed = HashingEmbedder()


def say(session, scope, message_id, text):
    session.turns.insert_turns(
        scope, [Message(id=message_id, role="user", content=text)], _embed.embed([text])
    )


@pytest.fixture
def stored(conn, session):
    rows = {
        "anonymous": seed(conn, "Caller's card ends 4421.", scope=ANONYMOUS),
        "bot": seed(conn, "Caller asked for billing.", scope=BOT_ONLY),
        "asha": seed(conn, "User lives in Pune.", scope=IDENTIFIED),
        "other": seed(conn, "Caller wants a refund.", scope=OTHER_CALL),
    }
    say(session, ANONYMOUS, "t1", "My card ends 4421.")
    say(session, IDENTIFIED, "t2", "I'm Asha, I live in Pune.")
    say(session, OTHER_CALL, "t3", "I want a refund.")
    DocumentIngester(_embed, Settings(_env_file=None)).ingest(
        session,
        ANONYMOUS,
        DocumentInput(text="Call notes: card ends 4421."),
        source_type="text",
        actor="t",
    )
    create_connector(session, ANONYMOUS, type="ivr", name="Call 7 recorder", actor="t")
    return rows


def status(conn, memory_id):
    return conn.execute("SELECT status FROM memories WHERE id = %s", (memory_id,)).fetchone()[0]


def kept_turns(conn):
    rows = conn.execute("SELECT message_id FROM turns WHERE forgotten_at IS NULL")
    return sorted(row[0] for row in rows)


def test_the_sessions_rows_with_no_user_are_forgotten_and_nothing_else(conn, session, stored):
    receipt = forget_session(session, "call-7", reason="ticket 3", actor="ops")

    assert (receipt.memories_forgotten, receipt.turns_forgotten) == (2, 1)
    assert (receipt.documents_forgotten, receipt.connectors_disconnected) == (1, 1)
    assert status(conn, stored["anonymous"]) == status(conn, stored["bot"]) == "forgotten"
    # The identified caller's rows go with their own forget; another call's stay.
    assert status(conn, stored["asha"]) == status(conn, stored["other"]) == "active"
    assert kept_turns(conn) == ["t2", "t3"]
    assert conn.execute(
        "SELECT title, status FROM documents WHERE session_id = 'call-7'"
    ).fetchone() == (None, "forgotten")
    assert conn.execute("SELECT name FROM connectors").fetchone() == ("forgotten",)
    entries = conn.execute(
        "SELECT count(*), count(user_id) FROM audit_log WHERE action = 'SESSION_FORGET'"
    ).fetchone()
    assert entries == (3, 0)  # two memories and the summary; no user named
    assert verify_log(session).ok


def test_one_agents_rows_only(conn, session, stored):
    receipt = forget_session(session, "call-7", reason="x", actor="ops", agent_id="ivr")

    assert receipt.memories_forgotten == 1
    assert status(conn, stored["bot"]) == "forgotten"
    assert status(conn, stored["anonymous"]) == "active"


def test_a_second_forget_finds_nothing_but_is_still_recorded(session, stored):
    forget_session(session, "call-7", reason="x", actor="ops")

    again = forget_session(session, "call-7", reason="x again", actor="ops")

    assert (again.memories_forgotten, again.turns_forgotten, again.documents_forgotten) == (
        0,
        0,
        0,
    )
    assert again.audit_seq > 0


def test_a_restore_brings_it_back_and_the_replay_forgets_it_again(conn, session, stored):
    with conn.transaction(force_rollback=True):  # as if a backup predates the forget
        forget_session(session, "call-7", reason="ticket 3", actor="ops")
        line = forget_ledger(session)[-1].model_dump_json()
    assert status(conn, stored["anonymous"]) == "active"
    receipt = parse_receipt(line)
    assert isinstance(receipt, SessionForgetReceipt)

    first = replay(session, [receipt], actor="restore-replay")
    again = replay(session, [receipt], actor="restore-replay")

    assert [r.outcome for r in first] == ["forgotten"]
    assert [r.outcome for r in again] == ["replayed_before"]
    assert status(conn, stored["anonymous"]) == "forgotten"
    assert status(conn, stored["asha"]) == "active"
    assert conn.execute("SELECT count(*) FROM audit_log WHERE action = 'FORGET'").fetchone() == (0,)


def test_the_route_is_for_admin_keys(client, conn, stored):  # noqa: F811
    body = {"reason": "ticket 3"}
    agent = bearer(conn, "acme-ops", prefix="acme:", access="erase")

    assert client.post("/sessions/call-7/forget", json=body, headers=agent).status_code == 403
    done = client.post("/sessions/call-7/forget", json=body, headers=bearer(conn, "ops"))

    assert done.status_code == 200, done.text
    assert done.json()["kind"] == "session" and done.json()["memories_forgotten"] == 2
    assert status(conn, stored["anonymous"]) == "forgotten"

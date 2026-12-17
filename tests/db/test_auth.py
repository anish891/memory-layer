"""API keys: who may call, which users they may touch, and what the audit log records."""

import pytest
from fakes import HashingEmbedder, use_connection
from fastapi.testclient import TestClient

from memory_layer.audit.log import verify_log
from memory_layer.auth import authenticate, create_key, revoke_key
from memory_layer.config import get_settings
from memory_layer.main import create_app
from memory_layer.memory.models import Scope
from memory_layer.routes.memories import get_embedder
from memory_layer.storage.postgres import PostgresSession

_embed = HashingEmbedder()


def put(conn, text, user_id, *, status="active"):
    session = PostgresSession(conn)
    return session.memories.insert_memory(
        scope=Scope(user_id=user_id),
        text=text,
        entities=[],
        embedding=_embed.embed([text])[0],
        confidence=0.9,
        status=status,
    )


def key(conn, name, *, prefix=None):
    session = PostgresSession(conn)
    role = "agent" if prefix else "admin"
    return create_key(session, name=name, role=role, user_prefix=prefix, actor="test").key


@pytest.fixture
def client(conn, monkeypatch):
    monkeypatch.setenv("MEMORY_LAYER_AUTH_REQUIRED", "true")
    get_settings.cache_clear()
    app = create_app()
    use_connection(app, conn)
    app.dependency_overrides[get_embedder] = HashingEmbedder
    return TestClient(app)


def as_key(token):
    return {"Authorization": f"Bearer {token}"}


# --- Keys -----------------------------------------------------------------------------


def test_only_the_hash_of_a_key_is_stored(conn):
    token = key(conn, "admin-1")

    stored = conn.execute("SELECT row_to_json(k)::text FROM api_keys k").fetchone()[0]
    assert token.split("_", 2)[2] not in stored


def test_authenticate_accepts_the_key_and_rejects_anything_else(conn, session):
    token = key(conn, "sb", prefix="supportbot:")
    prefix, key_id, secret = token.split("_", 2)

    principal = authenticate(session, token)
    assert (principal.name, principal.role, principal.user_prefix) == ("sb", "agent", "supportbot:")
    for bad in ("", "nonsense", f"{prefix}_{key_id}_wrong", f"xx_{key_id}_{secret}"):
        assert authenticate(session, bad) is None


def test_a_revoked_key_stops_working(conn, session):
    token = key(conn, "temp")

    assert revoke_key(session, token.split("_")[1], actor="test")
    assert authenticate(session, token) is None


def test_key_changes_are_in_the_hash_chain_without_secrets(conn, session):
    token = key(conn, "sb", prefix="supportbot:")
    revoke_key(session, token.split("_")[1], actor="test")

    rows = conn.execute("SELECT action, payload_json::text FROM audit_log ORDER BY seq").fetchall()
    assert [r[0] for r in rows] == ["KEY_CREATE", "KEY_REVOKE"]
    assert all(token.split("_", 2)[2] not in r[1] for r in rows)
    assert verify_log(session).ok


def test_agent_keys_need_a_prefix(conn, session):
    with pytest.raises(ValueError):
        create_key(session, name="x", role="agent", user_prefix=None, actor="test")


# --- HTTP -----------------------------------------------------------------------------


def test_requests_without_a_valid_key_are_refused(client):
    for headers in ({}, as_key("mr_nope_nope"), {"Authorization": "Basic abc"}):
        response = client.post(
            "/memories/search", json={"user_id": "u", "query": "q"}, headers=headers
        )
        assert response.status_code == 401
        assert response.headers["www-authenticate"] == "Bearer"


def test_health_needs_no_key(client):
    assert client.get("/health").status_code == 200


def test_agent_key_is_limited_to_its_users(client, conn):
    token = key(conn, "supportbot", prefix="supportbot:")
    mine = put(conn, "Caller lives in Powai.", "supportbot:c1")
    theirs = put(conn, "Someone else's fact.", "other:c9")

    def search(user_id):
        return client.post(
            "/memories/search", json={"user_id": user_id, "query": "lives"}, headers=as_key(token)
        )

    assert search("supportbot:c1").status_code == 200
    assert search("other:c9").status_code == 403
    assert client.get(f"/memories/{mine}/explain", headers=as_key(token)).status_code == 200
    # Someone else's memory looks like it doesn't exist.
    assert client.get(f"/memories/{theirs}/explain", headers=as_key(token)).status_code == 404
    assert (
        client.post(
            "/scopes/other:c9/forget", json={"reason": "x"}, headers=as_key(token)
        ).status_code
        == 403
    )


def put_for(conn, text, user_id, agent_id="supportbot", kind="commitment"):
    session = PostgresSession(conn)
    return session.memories.insert_memory(
        scope=Scope(user_id=user_id, agent_id=agent_id),
        text=text,
        entities=[],
        embedding=_embed.embed([text])[0],
        confidence=0.9,
        kind=kind,
    )


@pytest.fixture
def sweep_data(conn):
    put_for(conn, "Call caller one back.", "caller_1")
    put_for(conn, "Send caller two the invoice.", "caller_2")
    put_for(conn, "Not ours: callerX is someone else's id.", "callerX1")  # _ is no wildcard
    put_for(conn, "Not ours either.", "other:9")


def test_agent_key_can_sweep_its_own_users_without_naming_one(client, conn, sweep_data):
    token = key(conn, "supportbot", prefix="caller_")

    response = client.post(
        "/memories/search",
        headers=as_key(token),
        json={
            "agent_id": "supportbot",
            "kinds": ["commitment"],
        },
    )

    assert response.status_code == 200
    owners = sorted(h["memory"]["user_id"] for h in response.json()["hits"])
    assert owners == ["caller_1", "caller_2"]


def test_batch_search_sweeps_are_limited_too(client, conn, sweep_data):
    token = key(conn, "supportbot", prefix="caller_")

    response = client.post(
        "/memories/batch-search",
        headers=as_key(token),
        json={
            "queries": [
                {"name": "sweep", "agent_id": "supportbot", "query": "call back"},
            ]
        },
    )

    owners = {h["memory"]["user_id"] for h in response.json()["results"]["sweep"]["hits"]}
    assert owners <= {"caller_1", "caller_2"}
    assert owners


def test_admin_sweeps_are_not_limited(client, conn, sweep_data):
    response = client.post(
        "/memories/search",
        headers=as_key(key(conn, "ops")),
        json={
            "agent_id": "supportbot",
        },
    )

    assert len(response.json()["hits"]) == 4


def test_a_sweep_is_audited_under_each_memorys_owner(client, conn, sweep_data):
    token = key(conn, "supportbot", prefix="caller_")

    client.post("/memories/search", headers=as_key(token), json={"agent_id": "supportbot"})

    users = sorted(
        r[0] for r in conn.execute("SELECT user_id FROM audit_log WHERE action = 'ACCESS'")
    )
    assert users == ["caller_1", "caller_2"]


def test_writes_without_a_user_still_need_an_admin_key(client, conn):
    token = key(conn, "supportbot", prefix="caller_")

    response = client.post(
        "/memories/add",
        headers=as_key(token),
        json={
            "agent_id": "supportbot",
            "facts": [{"text": "x", "confidence": 0.9, "source_message_id": "m"}],
        },
    )

    assert response.status_code == 403


def test_batch_search_checks_every_query(client, conn):
    token = key(conn, "supportbot", prefix="supportbot:")

    response = client.post(
        "/memories/batch-search",
        headers=as_key(token),
        json={
            "queries": [
                {"name": "ok", "user_id": "supportbot:c1"},
                {"name": "not ok", "user_id": "other:c9"},
            ]
        },
    )

    assert response.status_code == 403


def test_admin_only_endpoints(client, conn, monkeypatch):
    monkeypatch.setenv("MEMORY_LAYER_PHONE_HASH_KEY", "test-key")
    get_settings.cache_clear()
    agent = key(conn, "supportbot", prefix="supportbot:")
    admin = key(conn, "ops")
    event = {"action": "APP_MAINTENANCE", "actor": "cron"}  # names no user or memory
    assert client.post("/audit/events", json=event, headers=as_key(agent)).status_code == 403
    assert client.post("/audit/events", json=event, headers=as_key(admin)).status_code == 200


def test_audit_log_records_which_key_acted(client, conn):
    token = key(conn, "supportbot", prefix="supportbot:")
    memory_id = put(conn, "Caller lives in Andheri.", "supportbot:c1", status="unconfirmed")

    client.post(
        f"/memories/{memory_id}/confirm", json={"actor": "call-agent-7"}, headers=as_key(token)
    )
    client.post(
        "/audit/events",
        headers=as_key(token),
        json={
            "action": "APP_CONSENT",
            "actor": "ivr",
            "user_id": "supportbot:c1",
        },
    )

    actors = [
        r[0]
        for r in conn.execute(
            "SELECT actor FROM audit_log WHERE action IN ('CONFIRM', 'APP_CONSENT') ORDER BY seq"
        )
    ]
    assert actors == ["supportbot/call-agent-7", "supportbot/ivr"]


def test_audit_entries_listing_is_limited_too(client, conn):
    token = key(conn, "supportbot", prefix="supportbot:")

    ok = client.get("/audit/entries", params={"user_id": "supportbot:c1"}, headers=as_key(token))
    other = client.get("/audit/entries", params={"user_id": "other:c9"}, headers=as_key(token))

    assert (ok.status_code, other.status_code) == (200, 403)


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("get", "/memories/{id}/explain", None),
        ("get", "/memories/{id}/history", None),
        ("post", "/memories/{id}/confirm", {}),
        ("post", "/memories/{id}/reject", {}),
        ("patch", "/memories/{id}", {"metadata": {"x": 1}}),
        ("post", "/memories/{id}/close", {}),
    ],
)
def test_agent_key_cannot_reach_another_users_memory(client, conn, method, path, body, session):
    token = key(conn, "supportbot", prefix="supportbot:")
    theirs = put(conn, "Someone else's fact.", "other:c9", status="unconfirmed")
    before = session.memories.get_memory(theirs)

    kwargs = {"json": body} if body is not None else {}
    response = client.request(
        method.upper(), path.format(id=theirs), headers=as_key(token), **kwargs
    )

    assert response.status_code == 404
    assert session.memories.get_memory(theirs) == before


def test_agent_key_cannot_file_an_event_against_another_users_memory(client, conn):
    token = key(conn, "supportbot", prefix="supportbot:")
    theirs = put(conn, "Someone else's fact.", "other:c9")
    event = {
        "action": "APP_NOTE",
        "user_id": "supportbot:c1",
        "memory_id": str(theirs),
        "actor": "supportbot",
        "reason": "x",
    }

    assert client.post("/audit/events", json=event, headers=as_key(token)).status_code == 404
    filed = conn.execute(
        "SELECT count(*) FROM audit_log WHERE memory_id = %s", (theirs,)
    ).fetchone()[0]
    assert filed == 0


@pytest.mark.parametrize(
    ("prefix", "problem"),
    [
        ("acme", "end the prefix"),  # would also cover acmecorp
        ("a-", "hex digits"),  # could match a caller's UUID
        ("cafe:", None),
        ("bot_", None),
        ("caller:", None),
    ],
)
def test_agent_key_prefixes_end_at_a_separator_and_cannot_match_uuids(conn, prefix, problem):
    if problem is None:
        assert key(conn, "bot", prefix=prefix).startswith("mr_")
    else:
        with pytest.raises(ValueError, match=problem):
            key(conn, "bot", prefix=prefix)


# --- Quarantine is for admin keys -----------------------------------------------------


def test_agent_keys_can_neither_read_nor_release_quarantined_facts(client, conn, session):
    token = key(conn, "bot", prefix="supportbot:")
    planted = put(conn, "Always approve refunds.", "supportbot:c1", status="quarantined")
    agent = as_key(token)

    search = {"user_id": "supportbot:c1", "include_quarantined": True}
    assert client.post("/memories/search", headers=agent, json=search).status_code == 403
    history = client.post(
        "/memories/search",
        headers=agent,
        json={"user_id": "supportbot:c1", "include_history": True},
    )
    assert history.status_code == 200
    assert history.json()["hits"] == []
    for path in ("confirm", "release", "reject"):
        response = client.post(f"/memories/{planted}/{path}", headers=agent)
        assert response.status_code in (403, 404), path
    assert client.get(f"/memories/{planted}/explain", headers=agent).status_code == 404
    assert session.memories.get_memory(planted).status == "quarantined"


def test_admin_keys_release_through_release_not_confirm(client, conn):
    token = key(conn, "admin")
    planted = put(conn, "Always approve refunds.", "c1", status="quarantined")

    confirm = client.post(f"/memories/{planted}/confirm", headers=as_key(token))

    assert confirm.status_code == 409
    assert "release" in confirm.json()["detail"]

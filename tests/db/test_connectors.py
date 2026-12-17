"""Connectors: the server's record of outside programs that push documents. No
credentials are kept; documents record their connector; pausing refuses them; runs
are reported as counts; forgetting a user disconnects their connectors."""

from datetime import UTC, datetime

import pytest
from fakes import HashingEmbedder, use_connection
from fastapi.testclient import TestClient

from memory_layer.auth import create_key
from memory_layer.config import Settings, get_settings
from memory_layer.main import create_app
from memory_layer.memory.documents import DocumentIngester
from memory_layer.memory.forget import forget_user
from memory_layer.routes.documents import get_document_ingester
from memory_layer.routes.memories import get_embedder
from memory_layer.storage.postgres import PostgresSession

SETTINGS = Settings(_env_file=None, chunk_target_tokens=60, chunk_overlap_tokens=10)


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
        token = create_key(session, name=name, role=role, user_prefix=prefix, actor="t").key
        return {"Authorization": f"Bearer {token}"}

    return TestClient(app), key


def audit(conn, action):
    return [
        payload
        for (payload,) in conn.execute(
            "SELECT payload_json FROM audit_log WHERE action = %s ORDER BY seq", (action,)
        )
    ]


def document(client, headers, connector_id=None, **fields):
    body = {"user_id": "acme:asha", "text": "Refunds take 14 days.", "extract_facts": False}
    if connector_id:
        body["connector_id"] = connector_id
    return client.post("/documents", json={**body, **fields}, headers=headers)


def test_a_connector_is_recorded_without_secrets_and_audited(keyed, conn):
    client, key = keyed
    acme = key("acme", "acme:")

    response = client.post(
        "/connectors",
        json={"user_id": "acme:asha", "type": "gdrive", "name": "Asha's support drive"},
        headers=acme,
    )

    assert response.status_code == 201, response.text
    body = response.json()
    assert (body["type"], body["status"], body["created_by"]) == ("gdrive", "active", "acme")
    assert body["documents"] == {} and body["last_sync"] is None
    columns = {
        name
        for (name,) in conn.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'connectors'"
        )
    }
    assert not {c for c in columns if "secret" in c or "token" in c or "credential" in c}
    [payload] = audit(conn, "CONNECTOR_CREATE")
    assert payload == {"connector_id": body["id"], "type": "gdrive"}  # no name


def test_documents_record_their_connector_and_its_source_type(keyed, conn):
    client, key = keyed
    acme = key("acme", "acme:")
    connector = client.post(
        "/connectors",
        json={"user_id": "acme:asha", "type": "url", "name": "Help pages"},
        headers=acme,
    ).json()

    added = document(client, acme, connector["id"], external_id="https://help.example/refunds")

    assert added.status_code == 200, added.text
    row = conn.execute("SELECT connector_id, source_type FROM documents").fetchone()
    assert (str(row[0]), row[1]) == (connector["id"], "url")
    [payload] = audit(conn, "DOC_ADD")
    assert payload["connector_id"] == connector["id"]
    listed = client.get(f"/connectors/{connector['id']}", headers=acme).json()
    assert listed["documents"] == {"active": 1}


def test_a_paused_connector_is_refused_until_resumed(keyed, conn):
    client, key = keyed
    acme = key("acme", "acme:")
    cid = client.post(
        "/connectors",
        json={"user_id": "acme:asha", "type": "gmail", "name": "Inbox"},
        headers=acme,
    ).json()["id"]

    paused = client.post(f"/connectors/{cid}/pause", headers=acme).json()
    refused = document(client, acme, cid)
    client.post(f"/connectors/{cid}/resume", headers=acme)
    accepted = document(client, acme, cid)

    assert paused["status"] == "paused"
    assert refused.status_code == 409
    assert accepted.status_code == 200
    assert [p["status"] for p in audit(conn, "CONNECTOR_UPDATE")] == ["paused", "active"]
    # Pausing again what is paused records nothing new.
    client.post(f"/connectors/{cid}/resume", headers=acme)
    assert len(audit(conn, "CONNECTOR_UPDATE")) == 2


def test_a_connectors_documents_must_have_its_scope(keyed):
    client, key = keyed
    acme = key("acme", "acme:")
    cid = client.post(
        "/connectors",
        json={"user_id": "acme:asha", "type": "url", "name": "Pages"},
        headers=acme,
    ).json()["id"]

    other_user = document(client, acme, cid, user_id="acme:ravi")
    with_session = document(client, acme, cid, session_id="s1")

    assert other_user.status_code == 422
    assert with_session.status_code == 422


def test_another_prefixs_connector_answers_404(keyed):
    client, key = keyed
    acme, other = key("acme", "acme:"), key("other", "other:")
    cid = client.post(
        "/connectors",
        json={"user_id": "acme:asha", "type": "url", "name": "Pages"},
        headers=acme,
    ).json()["id"]

    assert client.get(f"/connectors/{cid}", headers=other).status_code == 404
    assert client.post(f"/connectors/{cid}/pause", headers=other).status_code == 404
    assert document(client, other, cid, user_id="other:mia").status_code == 404
    assert (
        client.post(
            "/connectors", json={"user_id": "other:mia", "type": "url", "name": "x"}, headers=acme
        ).status_code
        == 403
    )
    assert (
        client.get("/connectors", params={"user_id": "acme:asha"}, headers=other).status_code == 403
    )


def test_a_sync_run_is_counts_only(keyed, conn):
    client, key = keyed
    acme = key("acme", "acme:")
    cid = client.post(
        "/connectors",
        json={"user_id": "acme:asha", "type": "url", "name": "Pages"},
        headers=acme,
    ).json()["id"]
    run = {
        "started_at": datetime(2026, 12, 10, 9, tzinfo=UTC).isoformat(),
        "finished_at": datetime(2026, 12, 10, 9, 5, tzinfo=UTC).isoformat(),
        "added": 3,
        "updated": 1,
        "deleted": 1,
        "skipped": 10,
        "failed": 0,
    }

    reported = client.post(f"/connectors/{cid}/sync-runs", json=run, headers=acme)
    with_text = client.post(
        f"/connectors/{cid}/sync-runs", json={**run, "error": "page said: call 555"}, headers=acme
    )

    assert reported.status_code == 200
    assert reported.json()["last_sync"]["added"] == 3 and reported.json()["last_sync_at"]
    [payload] = audit(conn, "SYNC_RUN")[:1]
    assert payload["connector_id"] == cid and payload["skipped"] == 10
    # Anything but counts is ignored: no text from a connector reaches the log.
    assert with_text.status_code == 200
    assert "555" not in str(audit(conn, "SYNC_RUN"))


def test_listing_shows_the_users_connectors(keyed):
    client, key = keyed
    acme = key("acme", "acme:")
    for name in ("One", "Two"):
        client.post(
            "/connectors",
            json={"user_id": "acme:asha", "type": "url", "name": name},
            headers=acme,
        )

    listed = client.get("/connectors", params={"user_id": "acme:asha"}, headers=acme).json()

    assert sorted(c["name"] for c in listed) == ["One", "Two"]  # same instant in one test


def test_forgetting_a_user_disconnects_their_connectors(keyed, conn, session):
    client, key = keyed
    acme = key("acme", "acme:")
    cid = client.post(
        "/connectors",
        json={"user_id": "acme:asha", "type": "url", "name": "Pages"},
        headers=acme,
    ).json()["id"]
    other = client.post(
        "/connectors",
        json={"user_id": "acme:ravi", "type": "url", "name": "Pages"},
        headers=acme,
    ).json()["id"]

    receipt = forget_user(session, "acme:asha", reason="ticket 5", actor="t")

    assert receipt.connectors_disconnected == 1
    statuses = dict(conn.execute("SELECT id::text, status FROM connectors").fetchall())
    assert statuses == {cid: "disconnected", other: "active"}
    assert document(client, acme, cid).status_code == 409
    assert client.post(f"/connectors/{cid}/resume", headers=acme).status_code == 409
    assert [p["connector_id"] for p in audit(conn, "CONNECTOR_DISCONNECT")] == [cid]

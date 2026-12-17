import pytest
from fakes import use_connection
from fastapi.testclient import TestClient

from memory_layer.audit.chain import AuditAction
from memory_layer.audit.log import append_entry
from memory_layer.main import create_app
from memory_layer.storage.postgres import PostgresStorage


@pytest.fixture
def client(conn):
    app = create_app()
    use_connection(app, conn)
    return TestClient(app)


def test_verify_endpoint_reports_clean_chain(client, conn, session):
    entry = append_entry(session, action=AuditAction.ADD, actor="test")

    body = client.get("/audit/verify").json()

    assert body == {
        "ok": True,
        "entries_checked": 1,
        "head_hash": entry.hash,
        "head_seq": 1,
        "since_seq": None,
        "first_break": None,
        "anchor": None,
        "full_check_at": None,  # a first full check reads everything
    }


def test_verify_endpoint_reports_tampering(client, conn, session):
    for _ in range(3):
        append_entry(session, action=AuditAction.ACCESS, actor="test")
    conn.execute("ALTER TABLE audit_log DISABLE TRIGGER audit_log_append_only")
    conn.execute("UPDATE audit_log SET reason = 'edited' WHERE seq = 2")

    body = client.get("/audit/verify").json()

    assert body["ok"] is False
    assert body["first_break"]["seq"] == 2


def test_ready_when_schema_is_migrated(database_url):
    app = create_app(PostgresStorage(database_url))
    with TestClient(app) as client:
        response = client.get("/health/ready")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "database": "ok", "model": "not loaded"}

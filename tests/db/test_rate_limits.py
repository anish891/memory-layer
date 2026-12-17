"""Per-key limits over HTTP: every request, and the tighter one for LLM calls."""

import pytest
from fakes import HashingEmbedder, use_connection
from fastapi.testclient import TestClient

from memory_layer.auth import create_key
from memory_layer.config import get_settings
from memory_layer.main import create_app
from memory_layer.routes.memories import get_embedder
from memory_layer.storage.postgres import PostgresSession, PostgresStorage


def make_client(conn, monkeypatch, *, auth, requests, llm, database_url=None):
    monkeypatch.setenv("MEMORY_LAYER_AUTH_REQUIRED", "true" if auth else "false")
    monkeypatch.setenv("MEMORY_LAYER_RATE_LIMIT_PER_MINUTE", str(requests))
    monkeypatch.setenv("MEMORY_LAYER_LLM_RATE_LIMIT_PER_MINUTE", str(llm))
    get_settings.cache_clear()
    # /health/ready checks the app's own pool, not the test connection, so give it the
    # test database; otherwise it would try whatever MEMORY_LAYER_DATABASE_URL points at.
    app = create_app(PostgresStorage(database_url) if database_url else None)
    use_connection(app, conn)
    app.dependency_overrides[get_embedder] = HashingEmbedder
    return TestClient(app)


def bearer(conn, name, prefix=None):
    session = PostgresSession(conn)
    role = "agent" if prefix else "admin"
    token = create_key(session, name=name, role=role, user_prefix=prefix, actor="test").key
    return {"Authorization": f"Bearer {token}"}


ADD = {"user_id": "acme:asha", "messages": [{"id": "m1", "role": "user", "content": "Hi."}]}


def test_each_key_gets_its_own_request_budget(conn, monkeypatch):
    client = make_client(conn, monkeypatch, auth=True, requests=3, llm=0)
    first, second = bearer(conn, "first"), bearer(conn, "second")

    codes = [client.get("/audit/verify", headers=first).status_code for _ in range(4)]

    assert codes == [200, 200, 200, 429]
    assert client.get("/audit/verify", headers=second).status_code == 200


def test_429_says_when_to_retry(conn, monkeypatch):
    client = make_client(conn, monkeypatch, auth=True, requests=1, llm=0)
    key = bearer(conn, "k")
    client.get("/audit/verify", headers=key)

    refused = client.get("/audit/verify", headers=key)

    assert refused.status_code == 429
    assert int(refused.headers["Retry-After"]) == 60
    assert "1 requests a minute" in refused.json()["detail"]


def test_llm_calls_have_a_tighter_limit_of_their_own(conn, monkeypatch):
    client = make_client(conn, monkeypatch, auth=True, requests=100, llm=2)
    key = bearer(conn, "bot", prefix="acme:")

    adds = [client.post("/memories/add", json=ADD, headers=key).status_code for _ in range(3)]

    # No LLM is configured, so allowed adds stop at 503; the third never gets that far.
    assert adds == [503, 503, 429]
    entries = client.get("/audit/entries", params={"user_id": "acme:1"}, headers=key)
    assert entries.status_code == 200  # reads still work
    # A full chain check reads the whole log: it counts as an expensive request.
    assert client.get("/audit/verify", headers=key).status_code == 429


def test_bad_keys_are_401_not_counted_against_real_ones(conn, monkeypatch):
    client = make_client(conn, monkeypatch, auth=True, requests=1, llm=0)
    for _ in range(5):
        bad = client.get("/audit/verify", headers={"Authorization": "Bearer mr_x_y"})
        assert bad.status_code == 401
    assert client.get("/audit/verify", headers=bearer(conn, "real")).status_code == 200


def test_without_auth_the_limit_is_per_client_address(conn, monkeypatch):
    client = make_client(conn, monkeypatch, auth=False, requests=2, llm=0)

    codes = [client.get("/audit/verify").status_code for _ in range(3)]

    assert codes == [200, 200, 429]


@pytest.mark.parametrize("path", ["/health", "/health/ready"])
def test_health_checks_are_never_limited(conn, monkeypatch, path, database_url):
    client = make_client(conn, monkeypatch, auth=True, requests=1, llm=1, database_url=database_url)
    with client:
        assert all(client.get(path).status_code == 200 for _ in range(5))

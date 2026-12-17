"""GET /metrics, against the real API."""

from test_screening_gaps import bearer, client, llm  # noqa: F401  (fixtures)


def test_metrics_are_for_admin_keys_and_count_requests(client, conn):  # noqa: F811
    admin = bearer(conn, "ops")
    agent = bearer(conn, "bot", prefix="acme:")
    client.post("/memories/search", json={"user_id": "acme:asha", "query": "x"}, headers=admin)

    assert client.get("/metrics", headers=agent).status_code == 403
    response = client.get("/metrics", headers=admin)

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    text = response.text
    assert 'route="/memories/search",status="200"' in text
    assert "memory_layer_audit_log_entries " in text
    assert "acme:asha" not in text

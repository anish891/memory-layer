"""GET /scopes: the user directory."""

from test_auth import as_key, client, key, put  # noqa: F401  (client is a fixture)


def test_lists_users_with_current_memories_newest_first(client, conn):  # noqa: F811
    token = key(conn, "ops")
    put(conn, "Asha lives in Pune.", "asha")
    put(conn, "Asha might be allergic.", "asha", status="unconfirmed")
    put(conn, "Ravi drives a Nexon.", "ravi")
    put(conn, "Gone.", "gone", status="superseded")

    body = client.get("/scopes", headers=as_key(token)).json()

    # One transaction gives every row the same now(), so ties fall back to user id.
    assert [u["user_id"] for u in body["users"]] == ["asha", "ravi"]
    asha = body["users"][0]
    assert (asha["memories"], asha["pending"]) == (2, 1)
    assert body["truncated"] is False


def test_limit_and_contains(client, conn):  # noqa: F811
    token = key(conn, "ops")
    for user in ("acme:1", "acme:2", "other:3"):
        put(conn, f"Fact about {user}.", user)

    limited = client.get("/scopes?limit=1", headers=as_key(token)).json()
    found = client.get("/scopes?contains=ACME", headers=as_key(token)).json()

    assert len(limited["users"]) == 1 and limited["truncated"] is True
    assert sorted(u["user_id"] for u in found["users"]) == ["acme:1", "acme:2"]


def test_agent_key_sees_only_its_prefix(client, conn):  # noqa: F811
    token = key(conn, "supportbot", prefix="supportbot:")
    put(conn, "Mine.", "supportbot:c1")
    put(conn, "Theirs.", "other:c9")

    body = client.get("/scopes", headers=as_key(token)).json()

    assert [u["user_id"] for u in body["users"]] == ["supportbot:c1"]


def test_needs_a_key(client):  # noqa: F811
    assert client.get("/scopes").status_code == 401

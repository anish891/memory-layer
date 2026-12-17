"""Key access levels (read, write, erase) and expiry: auth.ROUTE_ACCESS, checked for
every request in db.get_principal."""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from test_prefix_scoping import CASES, _template, acme  # noqa: F401  (fixture)
from test_screening_gaps import bearer, client, llm  # noqa: F401  (fixtures)

from memory_layer import keys as cli
from memory_layer.auth import access_needed, authenticate, create_key
from memory_layer.storage.postgres import PostgresSession

LEVEL = {"read": 0, "write": 1, "erase": 2}
ERASING = {
    ("POST", "/scopes/{user_id}/forget"),
    ("POST", "/memories/{memory_id}/forget"),
    ("POST", "/sessions/{session_id}/forget"),
    ("POST", "/scopes/{user_id}/revert"),
    ("POST", "/imports/revert"),
    ("DELETE", "/documents/{document_id}"),
    ("POST", "/connectors/{connector_id}/disconnect"),
}


def _declared(path: str) -> str:
    # User and session ids may hold slashes: those routes declare them as paths.
    return path.replace("{user_id}", "{user_id:path}").replace("{session_id}", "{session_id:path}")


def test_every_route_needs_what_it_should(client):  # noqa: F811
    spec = client.app.openapi()["paths"]  # type: ignore[attr-defined]
    for path, operations in spec.items():
        for method in (m.upper() for m in operations):
            needed = access_needed(method, _declared(path))
            if (method, path) in ERASING:
                assert needed == "erase", (method, path)
            elif method == "GET" or path in (
                "/memories/search",
                "/memories/batch-search",
                "/hooks/session-start",
                "/hooks/prompt",
            ):
                assert needed == "read", (method, path)
            else:
                assert needed == "write", (method, path)


@pytest.mark.parametrize("level", ["read", "write"])
@pytest.mark.parametrize(
    ("method", "path", "body", "params", "headers", "_"),
    CASES,
    ids=[f"{method} {path}" for method, path, *_ in CASES],
)
def test_a_key_may_only_do_what_its_level_allows(
    client,  # noqa: F811
    conn,
    acme,  # noqa: F811
    level,
    method,
    path,
    body,
    params,
    headers,
    _,
):
    # A key for acme's own prefix, so only its access level can refuse it.
    key = bearer(conn, f"{level}-key", prefix="acme:", access=level)
    needed = access_needed(method, _declared(_template(path)))
    for placeholder, value in acme.items():
        path = path.replace(placeholder, value)
    # Allowed requests really run (the fake LLM has nothing scripted for them): only
    # whether access refused them matters here, so a server error is just an answer.
    api = TestClient(client.app, raise_server_exceptions=False)  # type: ignore[attr-defined]

    response = api.request(
        method, path, json=body, params=params, headers={**key, **(headers or {})}
    )

    refused = response.status_code == 403 and f"may {level} only" in response.text
    assert refused == (LEVEL[needed] > LEVEL[level]), (response.status_code, response.text)


def test_new_agent_keys_write_and_admin_keys_erase_by_default(conn):
    session = PostgresSession(conn)
    agent = create_key(session, name="bot", role="agent", user_prefix="acme:", actor="t")
    admin = create_key(session, name="ops", role="admin", user_prefix=None, actor="t")

    assert authenticate(session, agent.key).access == "write"  # type: ignore[union-attr]
    assert authenticate(session, admin.key).access == "erase"  # type: ignore[union-attr]
    # Keys from before levels existed keep everything they could do.
    (default,) = conn.execute(
        "SELECT column_default FROM information_schema.columns "
        "WHERE table_name = 'api_keys' AND column_name = 'access'"
    ).fetchone()
    assert "erase" in default


def test_an_expired_key_is_refused_like_a_revoked_one(client, conn):  # noqa: F811
    session = PostgresSession(conn)
    past = datetime.now(UTC) - timedelta(minutes=1)
    soon = datetime.now(UTC) + timedelta(days=1)
    expired = create_key(
        session, name="old", role="admin", user_prefix=None, actor="t", expires_at=past
    )
    valid = create_key(
        session, name="new", role="admin", user_prefix=None, actor="t", expires_at=soon
    )

    assert authenticate(session, expired.key) is None
    assert (
        client.get("/scopes", headers={"Authorization": f"Bearer {expired.key}"}).status_code == 401
    )
    assert (
        client.get("/scopes", headers={"Authorization": f"Bearer {valid.key}"}).status_code == 200
    )
    payload = conn.execute(
        "SELECT payload_json FROM audit_log WHERE action = 'KEY_CREATE' ORDER BY seq DESC LIMIT 1"
    ).fetchone()[0]
    assert payload["access"] == "erase" and payload["expires_at"].startswith(
        soon.date().isoformat()
    )


def test_the_command_makes_and_lists_levels_and_expiry(conn, session, monkeypatch, capsys):
    from contextlib import contextmanager

    @contextmanager
    def same(_settings):
        yield session

    monkeypatch.setattr(cli, "script_session", same)
    monkeypatch.setattr(
        "sys.argv",
        [
            "keys",
            "create",
            "--name",
            "dash",
            "--user-prefix",
            "acme:",
            "--access",
            "read",
            "--expires-in",
            "30",
        ],
    )
    cli.main()
    made = capsys.readouterr().out
    monkeypatch.setattr("sys.argv", ["keys", "list"])
    cli.main()
    listed = capsys.readouterr().out

    assert "access read" in made and "until" in made
    assert "dash" in listed and " read " in listed and "until" in listed
    monkeypatch.setattr(
        "sys.argv", ["keys", "create", "--name", "x", "--admin", "--access", "read"]
    )
    with pytest.raises(SystemExit, match="admin keys can do everything"):
        cli.main()

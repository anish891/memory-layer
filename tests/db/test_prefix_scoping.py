"""Key scoping, route by route: an agent key for the "other:" prefix, with auth on,
can't read, change or learn about a user under "acme:" through any route, and a
refused request changes nothing. A new route without a case here fails
test_every_route_has_a_case, so scoping is decided for it on purpose."""

import datetime as dt

import pytest
from test_imports import FIRST, REPLY, THREAD, facts, post, thread
from test_screening_gaps import bearer, client, llm  # noqa: F401  (fixtures)

USER = "acme:asha"
MEMORY, DOCUMENT, CONNECTOR, JOB = "{memory_id}", "{document_id}", "{connector_id}", "{job_id}"


def _run(started=True):
    when = dt.datetime(2026, 12, 1, tzinfo=dt.UTC).isoformat()
    return {"started_at": when, "finished_at": when}


# method, path, JSON body (or None), query params, headers, the refusal expected.
# 403: the request names a user outside the key's prefix. 404: it names an object
# (memory, document, connector) the key may not see, which looks like one that
# doesn't exist, so the key can't learn which ids do.
CASES = [
    (
        "POST",
        "/memories/add",
        {"user_id": USER, "messages": [{"role": "user", "content": "hi"}]},
        None,
        None,
        403,
    ),
    ("POST", "/memories/search", {"user_id": USER, "query": "Bengaluru"}, None, None, 403),
    (
        "POST",
        "/memories/batch-search",
        {"queries": [{"name": "a", "user_id": USER, "query": "x"}]},
        None,
        None,
        403,
    ),
    ("POST", f"/memories/{MEMORY}/confirm", None, None, None, 404),
    ("POST", f"/memories/{MEMORY}/forget", {"reason": "x"}, None, None, 404),
    # A session's rows with no user id: no prefix covers them, so admin keys only.
    ("POST", "/sessions/call-7/forget", {"reason": "x"}, None, None, 403),
    ("POST", f"/memories/{MEMORY}/release", None, None, None, 403),  # admin keys only
    ("POST", f"/memories/{MEMORY}/reject", None, None, None, 404),
    ("PATCH", f"/memories/{MEMORY}", {"expires_at": None}, None, None, 404),
    ("POST", f"/memories/{MEMORY}/close", {}, None, None, 404),
    ("GET", f"/memories/{MEMORY}/explain", None, None, None, 404),
    ("GET", f"/memories/{MEMORY}/history", None, None, None, 404),
    ("GET", f"/scopes/{USER}/turns", None, None, None, 403),
    ("GET", f"/scopes/{USER}/export", None, {"reason": "x"}, None, 403),
    ("GET", f"/scopes/{USER}/prefetch", None, None, None, 403),
    ("POST", f"/scopes/{USER}/forget", {"reason": "x"}, None, None, 403),
    ("POST", f"/scopes/{USER}/revert", {"reason": "x", "trust": ["user"]}, None, None, 403),
    ("GET", f"/scopes/{USER}/profile", None, None, None, 403),
    ("POST", f"/scopes/{USER}/profile/refresh", None, None, None, 403),
    ("POST", f"/scopes/{USER}/reflect", None, None, None, 403),
    ("POST", "/imports", thread(FIRST, user_id=USER), None, None, 403),
    ("GET", "/imports", None, {"user_id": USER}, None, 403),
    ("POST", "/imports/revert", {"user_id": USER, "kind": "gmail", "reason": "x"}, None, None, 403),
    (
        "POST",
        "/documents",
        {"user_id": USER, "text": "Lease ends in March.", "extract_facts": False},
        None,
        None,
        403,
    ),
    ("GET", "/documents", None, {"user_id": USER}, None, 403),
    ("GET", f"/documents/{DOCUMENT}", None, None, None, 404),
    ("DELETE", f"/documents/{DOCUMENT}", {"reason": "x"}, None, None, 404),
    ("POST", "/connectors", {"user_id": USER, "type": "url", "name": "Docs"}, None, None, 403),
    ("GET", "/connectors", None, {"user_id": USER}, None, 403),
    ("GET", f"/connectors/{CONNECTOR}", None, None, None, 404),
    ("POST", f"/connectors/{CONNECTOR}/pause", None, None, None, 404),
    ("POST", f"/connectors/{CONNECTOR}/resume", None, None, None, 404),
    ("POST", f"/connectors/{CONNECTOR}/sync-runs", _run(), None, None, 404),
    (
        "POST",
        f"/connectors/{CONNECTOR}/disconnect",
        {"reason": "x", "dry_run": False},
        None,
        None,
        404,
    ),
    (
        "POST",
        "/audit/events",
        {"action": "APP_NOTE", "actor": "x", "user_id": USER},
        None,
        None,
        403,
    ),
    ("GET", "/audit/entries", None, {"user_id": USER}, None, 403),
    ("GET", f"/jobs/{JOB}", None, None, None, 404),
    ("POST", "/hooks/session-start", {}, None, {"X-Memory-Layer-User-Id": USER}, 403),
    (
        "POST",
        "/hooks/prompt",
        {"prompt": "where do I live"},
        None,
        {"X-Memory-Layer-User-Id": USER},
        403,
    ),
    (
        "POST",
        "/hooks/prompt/save",
        {"prompt": "I live in Pune"},
        None,
        {"X-Memory-Layer-User-Id": USER},
        403,
    ),
]

# Routes about no user, checked elsewhere or open to any key on purpose.
NO_USER = {
    ("GET", "/health"),
    ("GET", "/health/ready"),
    ("GET", "/metrics"),  # admin keys only (tests/db/test_metrics.py)
    ("GET", "/audit/verify"),  # ids and hashes only; any key may check the chain
    ("GET", "/scopes"),  # filtered to the key's prefix: test_sweeps_see_only_their_prefix
}


def _template(path: str) -> str:
    for value, name in (
        (USER, "{user_id}"),
        (MEMORY, "{memory_id}"),
        (DOCUMENT, "{document_id}"),
        (CONNECTOR, "{connector_id}"),
        (JOB, "{job_id}"),
        ("call-7", "{session_id}"),
    ):
        path = path.replace(value, name)
    return path


def test_every_route_has_a_case(client):  # noqa: F811
    routes = {
        (method.upper(), path)
        for path, operations in client.app.openapi()["paths"].items()  # type: ignore[attr-defined]
        for method in operations
    }
    covered = {(method, _template(path)) for method, path, *_ in CASES} | NO_USER
    assert routes - covered == set(), "add a case for each new route"


@pytest.fixture
def acme(client, conn, llm):  # noqa: F811
    """Data under acme:, made with an admin key: a memory, turns, an import, a
    document and a connector. Returns the ids the cases name."""
    admin = bearer(conn, "ops")
    llm.queue(facts(("User lives in Bengaluru.", f"{THREAD}#g1")))
    assert post(client, admin, thread(FIRST, REPLY, user_id=USER)).status_code == 200
    document = client.post(
        "/documents",
        json={"user_id": USER, "text": "The lease ends in March.", "extract_facts": False},
        headers=admin,
    )
    connector = client.post(
        "/connectors", json={"user_id": USER, "type": "url", "name": "Docs"}, headers=admin
    )
    job = client.post(
        "/documents",
        params={"wait": "false"},
        json={"user_id": USER, "text": "Notes for later.", "extract_facts": False},
        headers=admin,
    )
    assert job.status_code == 202, job.text
    (memory_id,) = conn.execute("SELECT id FROM memories WHERE user_id = %s", (USER,)).fetchone()
    return {
        MEMORY: str(memory_id),
        DOCUMENT: document.json()["document_id"],
        CONNECTOR: connector.json()["id"],
        JOB: job.json()["id"],
    }


def snapshot(conn):
    """Everything a refused request must leave alone, the audit log included."""
    return conn.execute(
        """
        SELECT (SELECT count(*) FROM audit_log),
               (SELECT string_agg(id::text || status, ',' ORDER BY id) FROM memories),
               (SELECT count(*) FROM turns WHERE forgotten_at IS NULL AND reverted_at IS NULL),
               (SELECT string_agg(id::text || status, ',' ORDER BY id) FROM documents),
               (SELECT string_agg(id::text || status, ',' ORDER BY id) FROM connectors),
               (SELECT count(*) FROM imports WHERE reverted_at IS NULL)
        """
    ).fetchone()


@pytest.mark.parametrize(
    ("method", "path", "body", "params", "headers", "expected"),
    CASES,
    ids=[f"{method} {path}" for method, path, *_ in CASES],
)
def test_another_prefixs_key_is_refused_and_changes_nothing(
    client,  # noqa: F811
    conn,
    acme,
    method,
    path,
    body,
    params,
    headers,
    expected,
):
    other = bearer(conn, "intruder", prefix="other:", access="erase")
    for placeholder, value in acme.items():
        path = path.replace(placeholder, value)
    before = snapshot(conn)

    response = client.request(
        method, path, json=body, params=params, headers={**other, **(headers or {})}
    )

    assert response.status_code == expected, response.text
    assert snapshot(conn) == before


def test_sweeps_see_only_their_prefix(client, conn, acme, llm):  # noqa: F811
    # A search that names no user (a sweep across an agent's users) is allowed, and
    # must return only the key's own prefix.
    admin = bearer(conn, "ops-2")
    other = bearer(conn, "intruder", prefix="other:", access="erase")
    llm.queue(facts(("User prefers email.", "m1")), facts())
    added = client.post(
        "/memories/add",
        json={
            "user_id": USER,
            "agent_id": "supportbot",
            "messages": [{"id": "m1", "role": "user", "content": "Email me please."}],
        },
        headers=admin,
    )
    assert added.status_code == 200, added.text
    sweep = {"agent_id": "supportbot", "query": "email"}

    found = client.post("/memories/search", json=sweep, headers=admin).json()["hits"]
    theirs = client.post("/memories/search", json=sweep, headers=other)
    users = client.get("/scopes", headers=other)

    assert [h["memory"]["user_id"] for h in found] == [USER]  # there is something to find
    assert theirs.status_code == 200 and theirs.json()["hits"] == []
    assert users.status_code == 200 and users.json()["users"] == []

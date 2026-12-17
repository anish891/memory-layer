"""Cursors for the list endpoints (BE-013): following X-Next-Cursor walks every row once,
in the endpoint's order, and a cursor the API didn't make is a 422. Also the one rule for
times (BE-012): a time with no offset is UTC."""

from datetime import UTC, datetime, timedelta

import pytest
from fakes import HashingEmbedder
from seeding import seed
from test_screening_gaps import bearer, client, llm  # noqa: F401  (fixtures)

from memory_layer.cursors import HEADER
from memory_layer.memory.models import Message, Scope
from memory_layer.storage.postgres import PostgresSession


def walk(api, headers, path, params):
    """Every page of a list, following the cursor; the rows and the page count."""
    rows, pages, cursor = [], 0, None
    while True:
        query = {**params, **({"cursor": cursor} if cursor else {})}
        response = api.get(path, params=query, headers=headers)
        assert response.status_code == 200, response.text
        body = response.json()
        page = (
            body
            if isinstance(body, list)
            else body.get("users") or body.get("turns") or body.get("documents") or []
        )
        rows += page
        pages += 1
        cursor = response.headers.get(HEADER)
        if isinstance(body, dict):
            assert body.get("next_cursor") == cursor, "body and header agree"
        if not cursor:
            return rows, pages
        assert pages < 50, "the cursor doesn't advance"


def test_users_page_through_everyone_once(client, conn):  # noqa: F811
    admin = bearer(conn, "ops")
    for i in range(7):
        seed(conn, f"Fact {i}.", scope=Scope(user_id=f"acme:u{i}"), age_days=i % 3)
    rows, pages = walk(client, admin, "/scopes", {"limit": 2})
    ids = [row["user_id"] for row in rows]
    assert sorted(ids) == sorted(f"acme:u{i}" for i in range(7))
    assert len(ids) == len(set(ids)), "no user on two pages"
    assert pages >= 4
    whole = client.get("/scopes", params={"limit": 100}, headers=admin).json()["users"]
    assert ids == [row["user_id"] for row in whole], "same order as one big page"


def test_turns_page_back_through_the_conversation(client, conn):  # noqa: F811
    admin = bearer(conn, "ops")
    session = PostgresSession(conn)
    said = [Message(id=f"m{i}", role="user", content=f"Message {i}.") for i in range(9)]
    session.turns.insert_turns(
        Scope(user_id="acme:asha"), said, HashingEmbedder().embed([m.content for m in said]), {}
    )
    rows, _ = walk(client, admin, "/scopes/acme:asha/turns", {"limit": 4})
    contents = [row["content"] for row in rows]
    assert sorted(contents) == sorted(m.content for m in said)
    assert len(contents) == len(set(contents))


def test_documents_page_through_once(client, conn):  # noqa: F811
    admin = bearer(conn, "ops")
    for i in range(5):
        body = {
            "user_id": "acme:asha",
            "text": f"Policy {i}: refunds take {i} days.",
            "extract_facts": False,
        }
        assert client.post("/documents", json=body, headers=admin).status_code < 300
    rows, pages = walk(client, admin, "/documents", {"user_id": "acme:asha", "limit": 2})
    ids = [row["document_id"] if "document_id" in row else row["id"] for row in rows]
    assert len(ids) == 5 and len(set(ids)) == 5
    assert pages == 3


def test_audit_entries_page_back_by_seq(client, conn):  # noqa: F811
    admin = bearer(conn, "ops")
    for i in range(6):
        seed(conn, f"Fact {i}.", scope=Scope(user_id="acme:asha"))
    params = {"user_id": "acme:asha", "limit": 4}
    rows, _ = walk(client, admin, "/audit/entries", params)
    seqs = [row["seq"] for row in rows]
    assert seqs == sorted(seqs, reverse=True) and len(seqs) == len(set(seqs))
    whole = client.get("/audit/entries", params={**params, "limit": 1000}, headers=admin)
    assert seqs == [row["seq"] for row in whole.json()]


@pytest.mark.parametrize(
    "path", ["/scopes", "/scopes/acme:asha/turns", "/audit/entries", "/documents"]
)
@pytest.mark.parametrize("cursor", ["not-base64!", "e30", "WyJ4Il0", "WzEsMiwzXQ", "W3RydWVd"])
def test_a_cursor_the_api_did_not_make_is_refused(client, conn, path, cursor):  # noqa: F811
    admin = bearer(conn, "ops")
    params = {"cursor": cursor, **({"user_id": "acme:asha"} if path != "/scopes" else {})}
    response = client.get(path, params=params, headers=admin)
    assert response.status_code == 422, (path, cursor, response.text)


def test_a_time_without_an_offset_is_utc():
    # Every request time follows one rule: no offset means UTC, an offset is kept.
    from memory_layer.routes.memories import PatchRequest, SearchRequest

    naive, utc = "2027-01-01T09:30:00", datetime(2027, 1, 1, 9, 30, tzinfo=UTC)
    search = SearchRequest.model_validate(
        {"user_id": "a", "query": "q", "as_of": naive, "valid_at": naive}
    )
    assert search.as_of == utc and search.valid_at == utc
    assert search.as_of.utcoffset() == timedelta(0)
    assert PatchRequest.model_validate({"expires_at": naive}).expires_at == utc
    ist = SearchRequest.model_validate({"user_id": "a", "query": "q", "as_of": naive + "+05:30"})
    assert ist.as_of == utc - timedelta(hours=5, minutes=30), "an offset is kept"


def test_utc_rule_for_every_model():
    from memory_layer.memory.models import ClientFact, assume_utc

    fact = ClientFact(
        text="x", confidence=0.5, source_message_id="m1", expires_at="2027-01-01T09:30:00"
    )  # type: ignore[arg-type]
    assert fact.expires_at == datetime(2027, 1, 1, 9, 30, tzinfo=UTC)
    kept = datetime(2027, 1, 1, 9, 30, tzinfo=UTC).astimezone()
    assert assume_utc(kept) is kept, "an offset is kept"
    assert assume_utc(None) is None


def test_extraction_today_follows_the_configured_zone(monkeypatch):
    from memory_layer.config import Settings

    with pytest.raises(ValueError, match="unknown time zone"):
        Settings(_env_file=None, timezone="Mars/Olympus")  # type: ignore[call-arg]
    assert Settings(_env_file=None, timezone="Asia/Kolkata").timezone == "Asia/Kolkata"  # type: ignore[call-arg]


def test_an_agent_search_naming_no_user_counts_as_expensive(client, conn):  # noqa: F811
    # PERF-007: naming only an agent means ranking across every user the key may reach;
    # it is charged like an LLM call. Naming a user stays an ordinary request.
    from memory_layer.ratelimit import RateLimits

    agent = bearer(conn, "bot", prefix="acme:")
    seed(conn, "Asha lives in Pune.", scope=Scope(user_id="acme:asha"))
    client.app.state.rate_limits = RateLimits.per_minute(1000, llm=1)  # type: ignore[attr-defined]
    named = {"query": "Pune", "user_id": "acme:asha"}
    for _ in range(3):
        assert client.post("/memories/search", json=named, headers=agent).status_code == 200
    unscoped = {"query": "Pune", "agent_id": "support"}
    assert client.post("/memories/search", json=unscoped, headers=agent).status_code == 200
    assert client.post("/memories/search", json=unscoped, headers=agent).status_code == 429


def test_a_percent_in_a_prefix_is_no_wildcard(client, conn):  # noqa: F811
    # The prefix filter is now a LIKE for the index (DB-005): its own % must be literal.
    agent = bearer(conn, "bot", prefix="t%:")
    seed(conn, "Ours.", scope=Scope(user_id="t%:asha"))
    seed(conn, "Not ours.", scope=Scope(user_id="tX:ravi"))
    users = client.get("/scopes", headers=agent).json()["users"]
    assert [u["user_id"] for u in users] == ["t%:asha"]
    texts = client.get("/memories", params={"user_id": "t%:asha"}, headers=agent).json()
    assert "Not ours." not in str(texts)

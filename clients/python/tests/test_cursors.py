"""Paging the list endpoints with the server's cursors: next_cursor on each result,
cursor= on the next call. tests/db/test_cursors.py in the main repo covers the server."""

import httpx
import pytest

from memory_layer_client import AsyncMemoryLayer, MemoryLayer, types

DOCUMENT = {
    "id": "d1",
    "source_type": "text",
    "trust": "external",
    "status": "active",
    "created_at": "2026-12-10T09:00:00Z",
    "updated_at": "2026-12-10T09:00:00Z",
    "chunks": 3,
    "facts_learned": 2,
}
ENTRY = {
    "seq": 7,
    "action": "ADD",
    "actor": "agent",
    "created_at": "2026-12-10T09:00:00Z",
    "prev_hash": "a" * 64,
    "hash": "b" * 64,
}


def recorder(*responses):
    seen: list[httpx.Request] = []
    queue = list(responses)

    def handle(request):
        seen.append(request)
        return queue.pop(0)

    return handle, seen


def make(*responses):
    handle, seen = recorder(*responses)
    http = httpx.Client(transport=httpx.MockTransport(handle))
    return MemoryLayer(http_client=http, base_url="https://mem.test"), seen


def test_documents_walk_every_page_by_the_header():
    client, seen = make(
        httpx.Response(200, json=[DOCUMENT], headers={"X-Next-Cursor": "c1"}),
        httpx.Response(200, json=[{**DOCUMENT, "id": "d2"}]),
    )
    first = client.documents("asha", limit=1)
    assert isinstance(first, list) and first.next_cursor == "c1"
    last = client.documents("asha", limit=1, cursor=first.next_cursor)
    assert [d.id for d in last] == ["d2"] and last.next_cursor is None
    assert "cursor" not in seen[0].url.params
    assert seen[1].url.params["cursor"] == "c1"


def test_audit_entries_carry_the_cursor_too():
    client, seen = make(httpx.Response(200, json=[ENTRY], headers={"X-Next-Cursor": "e1"}))
    page = client.audit_entries("asha", cursor="e0")
    assert isinstance(page, types.Page) and page.next_cursor == "e1"
    assert seen[0].url.params["cursor"] == "e0"


def test_users_and_turns_read_next_cursor_from_the_body():
    client, seen = make(
        httpx.Response(200, json={"users": [], "next_cursor": "u1"}),
        httpx.Response(200, json={"user_id": "asha", "turns": [], "next_cursor": None}),
    )
    assert client.users(cursor="u0").next_cursor == "u1"
    assert client.turns("asha", cursor="t0").next_cursor is None
    assert [r.url.params["cursor"] for r in seen] == ["u0", "t0"]


@pytest.mark.anyio
async def test_the_async_client_pages_the_same_way():
    handle, seen = recorder(
        httpx.Response(200, json=[DOCUMENT], headers={"X-Next-Cursor": "c1"}),
    )
    http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    async with AsyncMemoryLayer("mr_k", base_url="https://mem.test", http_client=http) as client:
        page = await client.documents("asha", cursor="c0")
    assert page.next_cursor == "c1"
    assert seen[0].url.params["cursor"] == "c0"

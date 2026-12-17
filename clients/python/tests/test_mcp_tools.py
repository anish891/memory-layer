"""The MCP server (memory_layer_client.mcp, which memory-layer-mcp runs) over the real
protocol, with an in-process MCP client and a fake HTTP API."""

import json

import httpx
import pytest

pytest.importorskip("mcp")

from mcp import Client

from memory_layer_client import AsyncMemoryLayer
from memory_layer_client.mcp import build_server

pytestmark = pytest.mark.anyio

WHEN = "2026-01-05T10:00:00Z"
HIT = {
    "rank": 1,
    "memory": {
        "id": "m-1",
        "text": "User lives in Pune.",
        "status": "active",
        "confidence": 0.9,
        "created_at": WHEN,
    },
    "breakdown": {"cosine": 0.8, "recency": 1.0, "confidence": 0.9, "graph": 0.0, "score": 0.77},
}

PROFILE = {
    "user_id": "asha",
    "version": 1,
    "lines": [],
    "model": "m",
    "prompt_version": "profile-v1",
    "memories_read": 3,
    "created_at": WHEN,
}
ENTRY = {
    "seq": 7,
    "action": "ADD",
    "actor": "t",
    "created_at": WHEN,
    "prev_hash": "0" * 64,
    "hash": "a" * 64,
}


@pytest.fixture
def anyio_backend():
    return "asyncio"


class FakeAPI:
    """Records requests and answers them from a table of (method, path) -> response."""

    def __init__(self, routes):
        self.routes = routes
        self.requests = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        self.requests.append((request.method, request.url.path, body))
        status, payload = self.routes.get((request.method, request.url.path), (404, {}))
        return httpx.Response(status, json=payload)


def client_for(fake, default_user="asha", *, destructive_tools=True):
    http = httpx.AsyncClient(transport=httpx.MockTransport(fake))
    api = AsyncMemoryLayer(base_url="http://api", http_client=http, max_retries=0)
    return Client(build_server(api, default_user, destructive_tools=destructive_tools))


ALL_TOOLS = {
    "add_memory",
    "search_memory",
    "prefetch_user",
    "explain_memory",
    "memory_history",
    "confirm_memory",
    "reject_memory",
    "close_item",
    "get_profile",
    "refresh_profile",
    "audit_entries",
    "verify_audit",
    "revert_sources",
    "forget_user",
    "add_document",
    "list_documents",
    "disconnect_connector",
}


async def test_exposes_the_tools_with_safety_hints():
    async with client_for(FakeAPI({})) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}

    assert set(tools) == ALL_TOOLS
    assert {name for name, tool in tools.items() if tool.annotations.destructive_hint} == {
        "confirm_memory",
        "forget_user",
        "revert_sources",
        "disconnect_connector",
    }
    read_only = {name for name, tool in tools.items() if tool.annotations.read_only_hint}
    assert read_only == {
        "search_memory",
        "prefetch_user",
        "explain_memory",
        "memory_history",
        "get_profile",
        "audit_entries",
        "verify_audit",
        "list_documents",
    }
    assert "reason" in tools["forget_user"].input_schema["required"]
    assert "reason" in tools["revert_sources"].input_schema["required"]
    assert "reason" in tools["disconnect_connector"].input_schema["required"]


async def test_destructive_tools_are_opt_in():
    http = httpx.AsyncClient(transport=httpx.MockTransport(FakeAPI({})))
    server = build_server(AsyncMemoryLayer(base_url="http://api", http_client=http), "asha")
    async with Client(server) as client:
        tools = {tool.name for tool in (await client.list_tools()).tools}

    assert tools == ALL_TOOLS - {"forget_user", "revert_sources", "disconnect_connector"}
    assert server.instructions is not None
    assert "forget_user" not in server.instructions
    assert "an admin does it" in server.instructions


async def test_the_stdio_server_marks_its_calls_as_mcp(monkeypatch):
    from memory_layer_client.mcp import VIA_HEADER, stdio_api_client

    seen = []

    def record(request):
        seen.append(request.headers.get(VIA_HEADER))
        return httpx.Response(200, json={"status": "ok", "version": "x", "database": "ok"})

    monkeypatch.setenv("MEMORY_LAYER_API_URL", "http://localhost:9")
    api = stdio_api_client()
    api._http._transport = httpx.MockTransport(record)
    await api.health()

    assert seen == ["mcp"]


async def test_tool_text_goes_in_as_role_tool():
    async with client_for(FakeAPI({})) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
    role = tools["add_memory"].input_schema["$defs"]["Turn"]["properties"]["role"]
    assert "'tool'" in role["description"]


async def test_search_passes_only_the_options_asked_for():
    turn = {"role": "user", "content": "I moved to Pune.", "said_at": "2026-01-05"}
    stored = {**turn, "id": "t-1", "message_id": "m1", "created_at": WHEN}
    payload = {"hits": [HIT], "turns": [{"rank": 1, "similarity": 0.8, "turn": stored}]}
    fake = FakeAPI({("POST", "/memories/search"): (200, payload)})

    async with client_for(fake) as client:
        result = await client.call_tool(
            "search_memory",
            {"query": "home", "as_of": "2026-03-01T00:00:00Z", "kinds": ["fact"], "turns_k": 3},
        )

    sent = fake.requests[0][2]
    assert {key: sent[key] for key in ("user_id", "query", "k", "as_of", "kinds", "turns_k")} == {
        "user_id": "asha",
        "query": "home",
        "k": 5,
        "as_of": "2026-03-01T00:00:00Z",
        "kinds": ["fact"],
        "turns_k": 3,
    }
    assert result.structured_content["turns"] == [turn]


async def test_read_tools_call_their_endpoints():
    fake = FakeAPI(
        {
            ("GET", "/scopes/asha/prefetch"): (200, {"user_id": "asha", "open_commitments": []}),
            ("GET", "/memories/m-1/history"): (
                200,
                {"memory_id": "m-1", "versions": [], "audit": []},
            ),
            ("GET", "/scopes/asha/profile"): (200, PROFILE),
            ("GET", "/audit/entries"): (200, [ENTRY]),
        }
    )

    async with client_for(fake) as client:
        brief = await client.call_tool("prefetch_user", {})
        history = await client.call_tool("memory_history", {"memory_id": "m-1"})
        profile = await client.call_tool("get_profile", {})
        entries = await client.call_tool("audit_entries", {"action": "ADD"})

    assert brief.structured_content["user_id"] == "asha"
    assert history.structured_content["memory_id"] == "m-1"
    assert profile.structured_content["lines"] == []
    [entry] = entries.structured_content["entries"]
    assert (entry["seq"], entry["action"]) == (7, "ADD")


async def test_audit_entries_sends_user_action_and_limit():
    seen = []

    def handle(request):
        seen.append(dict(request.url.params))
        return httpx.Response(200, json=[])

    async with client_for(handle) as client:
        await client.call_tool("audit_entries", {"action": "FORGET", "limit": 5})

    assert seen == [{"user_id": "asha", "action": "FORGET", "limit": "5"}]


async def test_verify_audit_passes_a_receipt_anchor():
    seen = []

    def handle(request):
        seen.append(dict(request.url.params))
        return httpx.Response(200, json={"ok": True, "entries_checked": 9, "head_hash": "h"})

    async with client_for(handle) as client:
        plain = await client.call_tool("verify_audit", {})
        anchored = await client.call_tool(
            "verify_audit", {"anchor_seq": 4, "anchor_hash": "a" * 64}
        )
        half = await client.call_tool("verify_audit", {"anchor_seq": 4})

    assert plain.structured_content["ok"] is True
    assert not anchored.is_error
    assert seen == [{}, {"anchor_seq": "4", "anchor_hash": "a" * 64}]
    assert half.is_error


async def test_confirm_reject_and_close_post_to_the_memory():
    memory = {"id": "m-1", "status": "active"}
    fake = FakeAPI(
        {
            ("POST", "/memories/m-1/confirm"): (200, memory),
            ("POST", "/memories/m-1/reject"): (200, memory),
            ("POST", "/memories/m-1/close"): (200, memory),
        }
    )

    async with client_for(fake) as client:
        await client.call_tool("confirm_memory", {"memory_id": "m-1", "source_excerpt": "yes"})
        await client.call_tool("reject_memory", {"memory_id": "m-1"})
        await client.call_tool("close_item", {"memory_id": "m-1", "note": "refund sent"})

    assert [(method, path, body) for method, path, body in fake.requests] == [
        ("POST", "/memories/m-1/confirm", {"source_excerpt": "yes"}),
        ("POST", "/memories/m-1/reject", {}),
        ("POST", "/memories/m-1/close", {"note": "refund sent"}),
    ]


async def test_confirm_conflict_reaches_the_model():
    fake = FakeAPI({("POST", "/memories/m-1/confirm"): (409, {"detail": "already settled"})})

    async with client_for(fake) as client:
        result = await client.call_tool("confirm_memory", {"memory_id": "m-1"})

    assert result.is_error
    assert "409: already settled" in result.content[0].text


async def test_revert_is_a_dry_run_unless_told_otherwise():
    fake = FakeAPI({("POST", "/scopes/asha/revert"): (200, {"dry_run": True, "reverted": []})})

    async with client_for(fake) as client:
        await client.call_tool("revert_sources", {"reason": "bad PDF", "trust": ["external"]})
        await client.call_tool(
            "revert_sources", {"reason": "bad PDF", "session_id": "s9", "dry_run": False}
        )

    assert fake.requests[0][2] == {"trust": ["external"], "reason": "bad PDF", "dry_run": True}
    assert fake.requests[1][2] == {"session_id": "s9", "reason": "bad PDF", "dry_run": False}


async def test_revert_without_sources_is_refused_before_the_api():
    fake = FakeAPI({})

    async with client_for(fake) as client:
        result = await client.call_tool("revert_sources", {"reason": "oops"})

    assert result.is_error
    assert "Name the sources" in result.content[0].text
    assert fake.requests == []


async def test_refresh_profile_posts():
    fake = FakeAPI({("POST", "/scopes/asha/profile/refresh"): (200, {**PROFILE, "version": 2})})

    async with client_for(fake) as client:
        result = await client.call_tool("refresh_profile", {})

    assert result.structured_content["version"] == 2


async def test_search_returns_a_compact_list():
    fake = FakeAPI({("POST", "/memories/search"): (200, {"hits": [HIT]})})

    async with client_for(fake) as client:
        result = await client.call_tool("search_memory", {"query": "where do I live"})

    assert not result.is_error
    assert result.structured_content == {
        "memories": [
            {
                "memory_id": "m-1",
                "text": "User lives in Pune.",
                "status": "active",
                "confidence": 0.9,
                "score": 0.77,
            }
        ]
    }
    _, _, body = fake.requests[0]
    assert (body["user_id"], body["query"], body["k"]) == ("asha", "where do I live", 5)


async def test_explicit_user_id_wins_over_the_default():
    fake = FakeAPI({("POST", "/memories/search"): (200, {"hits": []})})

    async with client_for(fake) as client:
        await client.call_tool("search_memory", {"query": "q", "user_id": "ravi"})

    assert fake.requests[0][2]["user_id"] == "ravi"


async def test_missing_user_is_a_tool_error():
    async with client_for(FakeAPI({}), default_user=None) as client:
        result = await client.call_tool("search_memory", {"query": "q"})

    assert result.is_error
    assert "MEMORY_LAYER_MCP_USER_ID" in result.content[0].text


async def test_add_passes_turns_through():
    fake = FakeAPI({("POST", "/memories/add"): (200, {"changes": [], "facts_extracted": 0})})
    turns = [{"role": "user", "content": "I live in Pune.", "id": "t1"}]

    async with client_for(fake) as client:
        await client.call_tool("add_memory", {"messages": turns, "session_id": "s1"})

    assert fake.requests[0][2] == {"user_id": "asha", "session_id": "s1", "messages": turns}


async def test_api_errors_reach_the_model_with_their_explanation():
    fake = FakeAPI({("POST", "/memories/add"): (503, {"detail": "LLM not configured"})})

    async with client_for(fake) as client:
        result = await client.call_tool(
            "add_memory", {"messages": [{"role": "user", "content": "hi"}]}
        )

    assert result.is_error
    assert "503: LLM not configured" in result.content[0].text


async def test_unreachable_api_is_a_tool_error():
    def refuse(request):
        raise httpx.ConnectError("connection refused")

    async with client_for(refuse) as client:
        result = await client.call_tool("explain_memory", {"memory_id": "m-1"})

    assert result.is_error
    assert "unreachable" in result.content[0].text


async def test_ids_cannot_reach_another_endpoint():
    sent = []

    def handle(request):
        sent.append(request.url.raw_path.decode())
        return httpx.Response(404, json={})

    async with client_for(handle) as client:
        await client.call_tool("reject_memory", {"memory_id": "../scopes/asha/profile/refresh"})
        await client.call_tool("prefetch_user", {"user_id": "ravi#x"})

    assert sent == [
        "/memories/..%2Fscopes%2Fasha%2Fprofile%2Frefresh/reject",
        "/scopes/ravi%23x/prefetch",
    ]


async def test_revert_with_only_empty_criteria_is_refused():
    fake = FakeAPI({})

    async with client_for(fake) as client:
        result = await client.call_tool(
            "revert_sources", {"reason": "oops", "source_message_ids": [], "trust": []}
        )

    assert result.is_error
    assert fake.requests == []


async def test_dot_ids_are_refused_before_the_api():
    sent = []

    def handle(request):
        sent.append(request.url.raw_path.decode())
        return httpx.Response(200, json={})

    async with client_for(handle) as client:
        result = await client.call_tool("forget_user", {"user_id": "..", "reason": "x"})

    assert result.is_error
    assert sent == []


async def test_search_says_where_a_memory_came_from_unless_the_user_said_it():
    external = {**HIT, "memory": {**HIT["memory"], "id": "m-2", "trust": "external"}}
    fake = FakeAPI({("POST", "/memories/search"): (200, {"hits": [HIT, external]})})

    async with client_for(fake) as client:
        result = await client.call_tool("search_memory", {"query": "bank"})

    first, second = result.structured_content["memories"]
    assert "source" not in first
    assert second["source"] == "external"


# --- Documents and connectors -------------------------------------------------------------

INGEST = {
    "document_id": "d-1",
    "version_id": "v-1",
    "version": 1,
    "status": "added",
    "chunks": 2,
}
CHUNK_HIT = {
    "rank": 1,
    "chunk": {
        "id": "ch-1",
        "document_id": "d-1",
        "version_id": "v-1",
        "version": 2,
        "title": "Refund policy",
        "heading": "Timing",
        "text": "Refunds take 14 days.",
        "char_start": 10,
        "char_end": 31,
        "trust": "external",
        "status": "active",
        "valid_from": WHEN,
    },
    "breakdown": {"cosine": 0.9, "recency": 1.0, "confidence": 1.0, "graph": 0.0, "score": 0.8},
}


async def test_add_document_sends_text_for_the_user():
    fake = FakeAPI({("POST", "/documents"): (200, INGEST)})

    async with client_for(fake) as client:
        result = await client.call_tool(
            "add_document",
            {"text": "Refunds take 14 days.", "title": "Refund policy", "external_id": ""},
        )

    assert fake.requests == [
        (
            "POST",
            "/documents",
            {
                "user_id": "asha",
                "title": "Refund policy",
                "extract_facts": True,
                "text": "Refunds take 14 days.",
            },
        )
    ]
    assert result.structured_content["document_id"] == "d-1"


async def test_search_returns_document_passages_only_when_asked():
    with_chunks = {"hits": [HIT], "turns": [], "chunks": [CHUNK_HIT]}
    fake = FakeAPI({("POST", "/memories/search"): (200, with_chunks)})
    plain = FakeAPI({("POST", "/memories/search"): (200, {"hits": [HIT], "turns": []})})

    async with client_for(fake) as client:
        result = await client.call_tool("search_memory", {"query": "refunds", "chunks_k": 3})
    async with client_for(plain) as client:
        without = await client.call_tool("search_memory", {"query": "refunds"})

    assert fake.requests[0][2]["chunks_k"] == 3
    assert "chunks_k" not in plain.requests[0][2]
    assert result.structured_content["chunks"] == [
        {
            "document_id": "d-1",
            "version": 2,
            "title": "Refund policy",
            "heading": "Timing",
            "text": "Refunds take 14 days.",
            "char_start": 10,
            "char_end": 31,
            "source": "external",
            "score": 0.8,
        }
    ]
    assert "chunks" not in without.structured_content


async def test_list_documents_reads_the_users_documents():
    summary = {
        "id": "d-1",
        "source_type": "upload",
        "title": "Refund policy",
        "trust": "external",
        "status": "active",
        "created_at": WHEN,
        "updated_at": WHEN,
    }
    fake = FakeAPI({("GET", "/documents"): (200, [summary])})

    async with client_for(fake) as client:
        result = await client.call_tool("list_documents", {"limit": 5})

    assert fake.requests[0][:2] == ("GET", "/documents")
    assert [d["id"] for d in result.structured_content["documents"]] == ["d-1"]


async def test_disconnect_connector_is_a_dry_run_unless_told_otherwise():
    receipt = {
        "receipt_id": "r-1",
        "connector_id": "c-1",
        "forget": True,
        "dry_run": True,
        "reason": "user asked",
        "disconnected_at": WHEN,
    }
    fake = FakeAPI({("POST", "/connectors/c-1/disconnect"): (200, receipt)})

    async with client_for(fake) as client:
        await client.call_tool(
            "disconnect_connector", {"connector_id": "c-1", "reason": "user asked", "forget": True}
        )
        await client.call_tool(
            "disconnect_connector",
            {"connector_id": "c-1", "reason": "user asked", "forget": True, "dry_run": False},
        )

    assert [body["dry_run"] for _, _, body in fake.requests] == [True, False]
    assert fake.requests[0][2] == {"reason": "user asked", "forget": True, "dry_run": True}


async def test_revert_can_name_documents():
    report = {
        "revert_id": "r",
        "user_id": "asha",
        "dry_run": True,
        "sources_matched": 1,
        "reverted": [],
        "restored": [],
        "kept": [],
        "turns_hidden": 0,
        "reason": "bad",
    }
    fake = FakeAPI({("POST", "/scopes/asha/revert"): (200, report)})

    async with client_for(fake) as client:
        await client.call_tool("revert_sources", {"reason": "bad", "document_ids": ["d-1"]})

    assert fake.requests[0][2]["document_ids"] == ["d-1"]
    assert fake.requests[0][2]["dry_run"] is True

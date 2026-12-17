"""MCP client -> MCP server -> real HTTP API -> Postgres, all in-process.
Only the LLM and the embedding model are fakes."""

import httpx
import pytest
from fakes import HashingEmbedder, ScriptedLLM, use_connection
from mcp import Client
from memory_layer_client import AsyncMemoryLayer
from memory_layer_client.mcp import build_server

from memory_layer.audit.log import verify_log
from memory_layer.config import Settings
from memory_layer.main import create_app
from memory_layer.memory.models import ExtractedFact, Extraction
from memory_layer.memory.write import MemoryWriter
from memory_layer.routes.memories import get_embedder, get_memory_writer

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def llm():
    return ScriptedLLM()


@pytest.fixture
def mcp_client(conn, llm):
    embedder = HashingEmbedder()
    app = create_app()
    use_connection(app, conn)
    app.dependency_overrides[get_embedder] = lambda: embedder
    app.dependency_overrides[get_memory_writer] = lambda: MemoryWriter(
        llm, embedder, Settings(_env_file=None)
    )
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app))
    api = AsyncMemoryLayer(base_url="http://api", http_client=http)
    return Client(build_server(api, default_user_id="asha", destructive_tools=True))


async def test_remember_recall_explain_forget(mcp_client, llm, conn, session):
    llm.queue(
        Extraction(
            facts=[
                ExtractedFact(text="User lives in Pune.", confidence=0.9, source_message_id="t1")
            ]
        )
    )

    async with mcp_client as client:
        added = await client.call_tool(
            "add_memory",
            {"messages": [{"id": "t1", "role": "user", "content": "I moved to Pune last year."}]},
        )
        assert added.structured_content["changes"][0]["relation"] == "NEW"

        found = await client.call_tool("search_memory", {"query": "where does the user live"})
        [memory] = found.structured_content["memories"]
        assert memory["text"] == "User lives in Pune."

        explained = await client.call_tool("explain_memory", {"memory_id": memory["memory_id"]})
        source = explained.structured_content["sources"][0]
        assert source["source_excerpt"] == "I moved to Pune last year."
        assert explained.structured_content["last_ranking"]["rank"] == 1

        receipt = await client.call_tool("forget_user", {"reason": "user asked in chat"})
        assert receipt.structured_content["memories_forgotten"] == 1

        after = await client.call_tool("search_memory", {"query": "where does the user live"})
        assert after.structured_content["memories"] == []

    report = verify_log(session)
    assert report.ok
    assert report.head_hash == receipt.structured_content["chain_head"]


async def test_audit_trail_tools_against_the_real_api(mcp_client, llm, conn):
    llm.queue(
        Extraction(
            facts=[
                ExtractedFact(text="User lives in Pune.", confidence=0.9, source_message_id="t1")
            ]
        )
    )

    async with mcp_client as client:
        await client.call_tool(
            "add_memory",
            {
                "messages": [{"id": "t1", "role": "user", "content": "I moved to Pune."}],
                "session_id": "s1",
            },
        )
        brief = await client.call_tool("prefetch_user", {})
        [recent] = brief.structured_content["recent_facts"]
        assert recent["text"] == "User lives in Pune."

        history = await client.call_tool("memory_history", {"memory_id": recent["id"]})
        assert [v["text"] for v in history.structured_content["versions"]] == [
            "User lives in Pune."
        ]

        entries = await client.call_tool("audit_entries", {"action": "ADD"})
        assert len(entries.structured_content["entries"]) == 1

        dry = await client.call_tool("revert_sources", {"reason": "test", "session_id": "s1"})
        assert dry.structured_content["dry_run"] is True
        assert dry.structured_content["reverted"] == [recent["id"]]
        still = await client.call_tool("search_memory", {"query": "where does the user live"})
        assert len(still.structured_content["memories"]) == 1

        receipt = await client.call_tool("forget_user", {"reason": "user asked in chat"})
        anchor = {
            "anchor_seq": receipt.structured_content["audit_seq"],
            "anchor_hash": receipt.structured_content["chain_head"],
        }
        report = await client.call_tool("verify_audit", anchor)
        assert report.structured_content["ok"] is True
        assert report.structured_content["anchor"] is not None


async def test_the_tools_keep_a_project_to_itself(mcp_client, llm, conn):
    web, api = "github.com/team/web", "github.com/team/api"
    llm.queue(
        Extraction(
            facts=[ExtractedFact(text="The api uses Go.", confidence=0.9, source_message_id="t1")]
        )
    )

    async with mcp_client as client:
        await client.call_tool(
            "add_memory",
            {
                "messages": [{"id": "t1", "role": "user", "content": "the api is in Go"}],
                "project": api,
            },
        )
        in_api = await client.call_tool("search_memory", {"query": "language", "project": api})
        in_web = await client.call_tool("search_memory", {"query": "language", "project": web})
        brief = await client.call_tool("prefetch_user", {"project": web})

    assert [m["text"] for m in in_api.structured_content["memories"]] == ["The api uses Go."]
    assert in_web.structured_content["memories"] == []
    assert brief.structured_content["recent_facts"] == []
    project = conn.execute("SELECT metadata->>'project' FROM memories").fetchone()[0]
    assert project == api

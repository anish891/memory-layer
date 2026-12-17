import json

import httpx
import pytest

pytest.importorskip("langchain_core")

from memory_layer_client import AsyncMemoryLayer, MemoryLayer
from memory_layer_client.integrations.langchain import memory_tools

HIT = {
    "rank": 1,
    "memory": {
        "id": "m1",
        "text": "Asha lives in Pune.",
        "confidence": 0.9,
        "status": "conflicted",
        "trust": "external",
        "created_at": "2026-11-30T00:00:00Z",
    },
    "breakdown": None,
}


def transport(seen):
    def handle(request):
        seen.append(json.loads(request.content))
        if request.url.path.endswith("/search"):
            return httpx.Response(200, json={"hits": [HIT], "turns": []})
        return httpx.Response(
            200,
            json={
                "changes": [{"relation": "NEW", "memory_id": "m2", "status": "active"}],
                "facts_extracted": 1,
                "facts_dropped": 0,
            },
        )

    return httpx.MockTransport(handle)


def test_tools_search_and_remember_for_one_user():
    seen = []
    client = MemoryLayer(
        base_url="https://mem.test", http_client=httpx.Client(transport=transport(seen))
    )
    search, remember = memory_tools(client, user_id="asha", k=3)

    found = search.invoke({"query": "where does she live"})
    stored = remember.invoke({"content": "I'm vegetarian"})

    assert search.name == "search_memory"
    assert found["memories"] == [
        {"id": "m1", "text": "Asha lives in Pune.", "status": "conflicted", "source": "external"}
    ]
    assert seen[0]["user_id"] == "asha" and seen[0]["k"] == 3
    assert stored == {"stored": [{"relation": "NEW", "status": "active"}]}
    assert seen[1]["messages"] == [{"role": "user", "content": "I'm vegetarian"}]


@pytest.mark.anyio
async def test_async_tools():
    seen = []
    http = httpx.AsyncClient(transport=transport(seen))
    search, _ = memory_tools(
        AsyncMemoryLayer(base_url="https://mem.test", http_client=http), user_id="asha"
    )
    found = await search.ainvoke({"query": "pune"})
    assert found["memories"][0]["id"] == "m1"


@pytest.fixture
def anyio_backend():
    return "asyncio"

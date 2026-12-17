"""/mcp with auth off (local development): only local hosts and origins get through, so
a web page can't reach a keyless local API by rebinding its own name to 127.0.0.1."""

import httpx
import pytest

from memory_layer.main import create_app

pytestmark = pytest.mark.anyio

INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "0"},
    },
}


@pytest.fixture
def anyio_backend():
    return "asyncio"


async def post(base_url, headers=None):
    app = create_app()
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base_url) as http,
    ):
        return await http.post(
            "/mcp",
            json=INITIALIZE,
            headers={"accept": "application/json, text/event-stream", **(headers or {})},
        )


async def test_a_local_host_is_served():
    response = await post("http://localhost:8000")

    assert response.status_code == 200
    assert response.json()["result"]["serverInfo"]["name"] == "memory_layer"


async def test_another_host_is_refused():
    response = await post("http://attacker.example")

    assert response.status_code == 421


async def test_another_origin_is_refused():
    response = await post("http://localhost:8000", {"origin": "http://attacker.example"})

    assert response.status_code == 403

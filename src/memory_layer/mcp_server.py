"""memory-layer-mcp: the MCP server for Claude Desktop, Cursor and other MCP clients.

The server lives in the client package (memory_layer_client.mcp, also installed as
memory-layer-client-mcp): one implementation of the tools, over the HTTP API, instead of
two copies that drift apart. This command runs it.

Run with: uv run memory-layer-mcp   (stdio transport)

Environment:
    MEMORY_LAYER_API_URL      where the API is (default http://localhost:8000)
    MEMORY_LAYER_API_KEY      an API key (python -m memory_layer.keys create ...)
    MEMORY_LAYER_MCP_USER_ID  user to act for when a tool call doesn't name one; handy
                            for a personal assistant that only ever has one user
"""

import sys


def main() -> None:
    try:
        from memory_layer_client.mcp import main as run
    except ImportError:
        sys.exit(
            "memory-layer-mcp runs the MCP server from the client package. Install it with:\n"
            '    pip install "memory-layer-client[mcp]"   (from a checkout: '
            'pip install "./clients/python[mcp]")'
        )
    run()


if __name__ == "__main__":
    main()

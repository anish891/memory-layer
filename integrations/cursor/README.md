# memory_layer for Grok Build (Cursor)

Gives the Grok Build desktop app (formerly Cursor: the Agents Window and the editor)
long-term memory from your own memory_layer server. The plugin connects to the API's `/mcp`
endpoint over HTTP and adds the memory skill: when to search, what to store, and how to
treat uncertain memories. For the `grok` terminal CLI, see [Grok CLI](../grok/README.md).

Needs a running memory_layer API that serves `/mcp` (0.9.0 or later).

## Install

In the app: **Customize** → **From GitHub Repository** → `anish891/memory-layer`, then
install `memory_layer`. Then set the plugin's variables (**Plugins** → **Configure**):

| Variable | What it is |
| --- | --- |
| `MEMORY_LAYER_API_URL` | Where the API runs, without `/mcp`, e.g. `http://localhost:8000` |
| `MEMORY_LAYER_API_KEY` | A memory_layer API key |
| `MEMORY_LAYER_MCP_USER_ID` | Whose memories the tools read and write |

Use https when the API isn't on your own machine: the key travels in a request header.
Teams can add the same repository as a team marketplace in the dashboard.

## Without the plugin

The connection alone is a block in `~/.cursor/mcp.json` (or a project's
`.cursor/mcp.json`), with the key read from your environment:

```json
{
  "mcpServers": {
    "memory_layer": {
      "url": "http://localhost:8000/mcp",
      "headers": {
        "Authorization": "Bearer ${env:MEMORY_LAYER_API_KEY}",
        "X-Memory-Layer-User-Id": "${env:MEMORY_LAYER_MCP_USER_ID}"
      }
    }
  }
}
```

Tools and what they do: the
[MCP section of the docs](../../docs/integrations.md#use-it-from-claude-desktop-or-cursor-mcp).

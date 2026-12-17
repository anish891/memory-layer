# memory_layer for the Grok CLI

Gives `grok` (Grok Build in the terminal) long-term memory from your own memory_layer
server. Two parts:

- **The connection**, in your Grok config: `grok` talks to the API's `/mcp` endpoint over
  HTTP, with your key read from an environment variable. Nothing else is installed.
- **This plugin**, which adds the memory skill: when to search, what to store, and how
  to treat uncertain memories.

For the Grok Build desktop app (formerly Cursor), see [Grok Build](../cursor/README.md).
Needs a running memory_layer API that serves `/mcp` (0.9.0 or later).

## 1. Connect grok to the API

Add this to `~/.grok/config.toml` (or a project's `.grok/config.toml`):

```toml
[mcp_servers.memory_layer]
url = "http://localhost:8000/mcp"
headers = { "Authorization" = "Bearer ${MEMORY_LAYER_API_KEY}", "X-Memory-Layer-User-Id" = "${MEMORY_LAYER_MCP_USER_ID}" }
```

Then set the two variables where `grok` starts (your shell profile, for example):

```bash
export MEMORY_LAYER_API_KEY=mr_...
export MEMORY_LAYER_MCP_USER_ID=me
```

`grok` fills `${...}` in headers from the environment, so the key stays out of the config
file. `grok mcp doctor` checks the connection. Use https when the API isn't on your own
machine: the key travels in a request header.

## 2. Add the skill

```bash
grok plugin marketplace add anish891/memory-layer
grok plugin install memory_layer --trust
```

The plugin carries only the skill: Grok plugins have no install-time settings for a key
or user id, which is why the connection lives in your config.

Tools and what they do: the
[MCP section of the docs](../../docs/integrations.md#use-it-from-claude-desktop-or-cursor-mcp).

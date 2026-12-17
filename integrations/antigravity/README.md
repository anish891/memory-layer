# memory_layer for Antigravity

Gives Antigravity CLI (`agy`, which replaced Gemini CLI for individual users) long-term
memory from your own memory_layer server. The plugin connects to the API's `/mcp` endpoint
over HTTP and adds the memory skill: when to search, what to store, and how to treat
uncertain memories.

Needs a running memory_layer API that serves `/mcp` (0.9.0 or later).

## Install

From a checkout of this repository:

```bash
agy plugin install ./integrations/antigravity
```

The plugin installs disabled until you set its variables with `/plugin`:

| Variable | What it is |
| --- | --- |
| `MEMORY_LAYER_API_URL` | Where the API runs, without `/mcp`, e.g. `http://localhost:8000` |
| `MEMORY_LAYER_API_KEY` | A memory_layer API key |
| `MEMORY_LAYER_MCP_USER_ID` | Whose memories the tools read and write |

Use https when the API isn't on your own machine: the key travels in a request header.

Antigravity documents installing from a GitHub URL for a plugin at a repository's root;
this one lives in a subfolder, so install it from a checkout as above.

Tools and what they do: the
[MCP section of the docs](../../docs/integrations.md#use-it-from-claude-desktop-or-cursor-mcp).

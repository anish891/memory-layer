# memory_layer for Claude Code

Gives Claude Code long-term memory from your own memory_layer server. The plugin connects
to the API's `/mcp` endpoint over HTTP: nothing is installed beside Claude Code, and the
API checks the key, limits and audits every tool call as it does any other request.

Needs a running memory_layer API that serves `/mcp` (0.9.0 or later; 0.10.0 or later to keep memory per project).

```text
/plugin marketplace add anish891/memory-layer
/plugin install memory_layer@memory_layer
```

The install asks for the API URL (without `/mcp`), an API key (stored in your OS
keychain), the user id the memories belong to, and which hooks to turn on. Change them later with
`/plugin configure memory_layer@memory_layer`. Use https when the API isn't on your own
machine: the key travels in a request header.

Tools: `search_memory`, `add_memory`, `prefetch_user`, `explain_memory`,
`memory_history`, `confirm_memory`, `reject_memory`, `close_item`, `get_profile`,
`refresh_profile`, `audit_entries`, `verify_audit`, `revert_sources`, `forget_user`,
`add_document`, `list_documents`, `disconnect_connector` (see
the [MCP section of the docs](../../docs/integrations.md#use-it-from-claude-desktop-or-cursor-mcp)). The bundled skill tells Claude when to use them. `revert_sources`, `forget_user`
and `disconnect_connector` appear only when the server sets
`MEMORY_LAYER_MCP_DESTRUCTIVE_TOOLS=true`.

The plugin also installs hooks, each a setting: a brief of what is known about you at
session start (on), the memories closest to each prompt (off), and saving your prompts
so memory_layer learns from them (off). They need `sh` and `curl`. Inside a git repository they keep memory to that project
(named by its `origin` remote): other repositories' memories stay out. Details and why two are
off: [Hooks](../../docs/integrations.md#hooks-automatic-memory-in-claude-code).

Without the plugin, the same connection is one command:

```bash
claude mcp add --transport http memory_layer http://localhost:8000/mcp \
  --header "Authorization: Bearer mr_..." --header "X-Memory-Layer-User-Id: me"
```

Other agents: [Codex](../codex/README.md); Cursor, Claude Desktop and any other MCP
client take the URL and headers in their own config (see the docs linked above).

## Privacy

The plugin sends conversation turns and queries (and, with "Save your prompts" on,
every prompt) only to the memory_layer API you point it at; nothing goes to the plugin's authors or any other service. What that server keeps,
and how it is erased, is set out in [Privacy and safety](../../docs/safety.md).

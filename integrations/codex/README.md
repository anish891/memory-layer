# memory_layer for Codex

Gives Codex long-term memory from your own memory_layer server. Two parts:

- **The connection**, in your Codex config: Codex talks to the API's `/mcp` endpoint over
  HTTP, with your key read from an environment variable. Nothing else is installed.
- **This plugin**, which adds the memory skill: when to search, what to store, and how
  to treat uncertain memories.

Needs a running memory_layer API that serves `/mcp` (0.9.0 or later; 0.10.0 or later to keep memory per project).

## 1. Connect Codex to the API

Add this to `~/.codex/config.toml` (or a trusted project's `.codex/config.toml`):

```toml
[mcp_servers.memory_layer]
url = "http://localhost:8000/mcp"
bearer_token_env_var = "MEMORY_LAYER_API_KEY"
env_http_headers = { "X-Memory-Layer-User-Id" = "MEMORY_LAYER_MCP_USER_ID" }
```

Then set the two variables where Codex starts (your shell profile, for example):

```bash
export MEMORY_LAYER_API_KEY=mr_...
export MEMORY_LAYER_MCP_USER_ID=me
```

The key stays out of the config file. `MEMORY_LAYER_MCP_USER_ID` is whose memories the
tools read and write when a call doesn't say; `?user_id=me` on the URL works too. Use
https when the API isn't on your own machine: the key travels in a request header.

## 2. Add the skill

```bash
codex plugin marketplace add anish891/memory-layer
```

Then install `memory_layer` from that marketplace, or enable it in `config.toml`:

```toml
[plugins."memory_layer@memory_layer"]
enabled = true
```

Codex plugins can't carry a server's key or user id (their bundled servers support only
OAuth), which is why the connection lives in your config and the plugin carries the skill
(and, for the desktop app, the hooks below).

## 3. Optional: hooks for memory without asking

Hooks bring memory in without the agent asking for it: a brief of what is known about you
at session start, and, if you turn them on, the memories closest to each prompt and
saving your prompts. What each does, and why two are off by default:
[Hooks](../../docs/integrations.md#hooks-automatic-memory-in-claude-code).

They read the same environment variables as the connection, plus the API's address and
three switches:

```bash
export MEMORY_LAYER_API_URL=http://localhost:8000
export MEMORY_LAYER_RECALL_AT_START=true        # the brief at session start (default true)
export MEMORY_LAYER_RECALL_EACH_PROMPT=false    # memories near each prompt (default false)
export MEMORY_LAYER_SAVE_PROMPTS=false          # keep and learn from prompts (default false)
```

**Codex CLI.** The CLI doesn't run hooks that come in a plugin (Codex 0.175.0 skips
them), so add them to `~/.codex/hooks.json` yourself, pointing at the script in a
checkout of this repository (or a copy of `hooks/memory-layer-hook.sh` anywhere):

```json
{
  "hooks": {
    "SessionStart": [
      {
        "matcher": "startup|resume|clear|compact",
        "hooks": [
          {
            "type": "command",
            "command": "sh /path/to/memory_layer/integrations/codex/hooks/memory-layer-hook.sh session-start",
            "timeout": 10
          }
        ]
      }
    ],
    "UserPromptSubmit": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "sh /path/to/memory_layer/integrations/codex/hooks/memory-layer-hook.sh prompt",
            "timeout": 10
          }
        ]
      }
    ]
  }
}
```

Inside a git repository the hooks keep memory to that project (named by its `origin`
remote; `MEMORY_LAYER_PROJECT` overrides it). Codex asks you to review new hooks before it
runs them (`/hooks`). The script needs `sh`
and `curl`, sends the key to `curl` on its standard input, and stays silent if anything
fails.

**Codex desktop app.** The plugin brings the same hooks (`hooks/hooks.json`); review and
trust them in the app.

Tools and what they do: the
[MCP section of the docs](../../docs/integrations.md#use-it-from-claude-desktop-or-cursor-mcp).

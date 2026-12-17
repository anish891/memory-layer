# Web pages, clients, imports and MCP

Part of the [memory_layer docs](../README.md#documentation).

## Inspector

`http://localhost:8000/inspect` is a read-only page over the API: a user's memories with
their score breakdowns, where each came from (excerpts, versions, conflicts, last
ranking, and for a fact learned from a document its title, version and characters, with
a flag when a newer version no longer says it), their audit trail, the profile, and a
button that verifies the hash chain. Search can show document passages too. The
Documents tab lists the user's documents with their versions, chunk offsets and audit
entries; the Connectors tab shows each connector's status and last sync. It
uses the key you type in (kept for the browser tab only), calls read endpoints only, so
every view is audited like any other read, and never renders memory text as HTML (a
memory can hold an attacker's markup). Strict Content-Security-Policy.

## Console

`http://localhost:8000/console` is the full web app: an overview with what the agent
would know at call start, a filterable memory table, a detail panel per memory (sources
and excerpts, a word diff between versions, score breakdown, audit trail), a review queue
for unconfirmed, quarantined and conflicting facts (confirm or reject several at once), the
conversation as kept with screening's placeholders marked and each message's memories,
"what changed" between two moments (rewritten, new and dropped beliefs), an entity graph,
a search lab that shows each part of every hit's score against its weight, the cited
profile, the audit log with chain verification (by the server, and again in the browser
with its own SHA-256 for the entries shown), and forget and revert, each with a printed
receipt. "Believed as of" applies to every view that searches.

Start at People (everyone the key may see, from `GET /scopes`) or type a user id. Every
page has its own URL (`/console#memories?u=asha&status=unconfirmed&id=<memory>`), chips
filter when clicked, `⌘K` opens a command palette, `?` lists the keyboard shortcuts, and
a "1 new change" button appears when an agent writes to the open user elsewhere.

For LLMs and browser agents: [`/console/llms.txt`](../src/memory_layer/console/llms.txt)
explains the URLs; `window.memory_layer.snapshot()` returns what the page shows as JSON
(also in `<script type="application/json" id="mr-state">`), `.markdown()` the same as
text, and "Copy for LLM" copies it. Rows carry `data-memory-id`, `data-status` and
similar attributes.

Unlike the inspector it can write (add, confirm, reject, close, edit metadata or expiry,
rewrite the profile, revert, forget), but only through the normal endpoints with the key
you type in, so every change is authorized and audited like any other call. Same strict
Content-Security-Policy; memory text is never rendered as HTML.

## TypeScript, LangChain, Vercel AI SDK, Claude Code

- **TypeScript:** [clients/typescript](../clients/typescript) (no dependencies; not on npm
  yet, so build it from that folder). It covers memories, documents and connectors.
  `memory-layer-client/ai` exports `memoryLayerTools({client, userId})` for the Vercel AI SDK.
- **LangChain / LangGraph:** `pip install "memory-layer-client[langchain]"`, then
  `memory_tools(client, user_id=...)` gives `search_memory` and `remember_this` tools
  for any agent (`create_react_agent(model, tools=...)`).
- **Claude Code plugin:** [integrations/claude-code](../integrations/claude-code),
  `/plugin marketplace add anish891/memory-layer` then `/plugin install memory_layer@memory_layer`.
  It connects to the API's [`/mcp`](#remote-the-apis-own-mcp) with the URL, key and user
  you give at install, and adds a memory skill.
- **Codex plugin:** [integrations/codex](../integrations/codex): the connection goes in
  `~/.codex/config.toml` (key from an environment variable), and the plugin, from
  `codex plugin marketplace add anish891/memory-layer`, adds the same memory skill.
- **Grok Build desktop (formerly Cursor):** [integrations/cursor](../integrations/cursor):
  add `anish891/memory-layer` under Customize → From GitHub Repository, install
  `memory_layer`, and set its three variables (URL, key, user).
- **Grok CLI:** [integrations/grok](../integrations/grok): the connection goes in
  `~/.grok/config.toml` (key from an environment variable), and
  `grok plugin marketplace add anish891/memory-layer` adds the memory skill.
- **Antigravity CLI:** [integrations/antigravity](../integrations/antigravity):
  `agy plugin install ./integrations/antigravity` from a checkout; it asks for the URL,
  key and user.
- **Gemini CLI** (now for Code Assist users): no extension, since Gemini CLI documents no way
  for an extension's settings to reach a remote server's headers. Add the server to
  `~/.gemini/settings.json` instead; the key is written into the file, so keep it
  readable only by you:

  ```json
  {
    "mcpServers": {
      "memory_layer": {
        "httpUrl": "http://localhost:8000/mcp",
        "headers": {"Authorization": "Bearer mr_...", "X-Memory-Layer-User-Id": "me"}
      }
    }
  }
  ```

None of the packages are on PyPI or npm yet; install them from this checkout until then.

## Hooks: automatic memory in Claude Code

With only the MCP tools, the agent uses memory when it decides to. The Claude Code plugin
also installs hooks, so memory comes in without being asked for. Each is a setting in
`/plugin configure memory_layer@memory_layer`:

| Setting | Default | What it does |
| --- | --- | --- |
| Brief at session start | on | At startup (and resume, clear, compact) adds the user's brief: open commitments and complaints, facts to confirm, recent facts. No LLM or embedding; one `ACCESS` audit entry |
| Recall on every prompt | off | Adds the three memories closest to each prompt, labelled as possibly unrelated |
| Save your prompts | off | Keeps each prompt as a user turn and learns lasting facts from it, after the prompt is answered (one LLM call on the server, counted against the key's LLM limit) |

Recall on every prompt is off because similarity can't tell related memories from
unrelated ones here: with bge-small, coding prompts scored 0.57-0.64 against related
memories and 0.55-0.58 against unrelated ones ("what's the weather like" against "User
deploys on Fridays": 0.56), so no cutoff keeps the noise out. Saving is off because what
someone types into a coding agent is theirs to decide to keep; saved prompts carry the
session id, so `revert_sources` with `session_id` undoes one session.

**Projects.** Inside a git repository, the hooks keep memory to that project. The script
names the project by the repository's `origin` remote (`github.com/owner/repo`, the same
on every clone; credentials in the URL are dropped), or by the repository folder's name
without a remote; `MEMORY_LAYER_PROJECT` overrides it. Then:

- the brief and prompt recall show that project's memories and those in no project,
  never another project's;
- saved prompts are tagged with the project (`metadata.project`), and the facts learned
  from them are compared only with that project's memories and untagged ones, so one
  repository's "uses npm" can't replace another's "uses pnpm";
- everything said inside a project is tagged with it, personal facts too ("call me
  Ani" said in one repository isn't shown in another). Facts added outside a project
  (by other apps, or with no repository) are untagged and seen everywhere.
- the agent's own tool calls follow: the brief names the project, and the memory skill
  tells the agent to pass it as `project` to `search_memory`, `add_memory` and
  `prefetch_user`. The API takes the same `project` on `/memories/add`,
  `/memories/search` and `/scopes/{user_id}/prefetch`, and so do both clients.

The hooks run a small POSIX shell script with `curl` (`hooks/memory-layer-hook.sh`),
which posts the hook's event to `/hooks/...` and prints the answer. The key reaches
`curl` on its standard input, never on its command line. Whatever goes wrong (no
`curl`, the API down, a bad key), the script prints nothing and the session carries on.
Windows needs a shell with `sh` and `curl` (Git Bash). Added context is marked as data,
not instructions, and kept under 2,000 characters.

Codex: the same script, with settings from `MEMORY_LAYER_*` environment variables. The
Codex CLI doesn't run a plugin's hooks, so they go in `~/.codex/hooks.json` (see
[the Codex plugin](../integrations/codex/README.md)); the desktop app takes them from the
plugin. Grok: not possible, since its hooks can't add context at session start or on a
prompt.

## Imports: email, pages and files

`POST /imports` brings in what another system already knows about a person: one version
of one source, as a thread (`messages`, each with a stable `id`) or a `document`:

```json
{"user_id": "acme:42", "source_id": "gmail:3f2a9c1d0b7e:18c1a", "kind": "gmail",
 "version": "530", "messages": [
   {"id": "g1", "role": "user", "content": "I moved to 14 Lake Road, Bengaluru.",
    "timestamp": "2023-03-14T10:30:00+05:30"},
   {"id": "g2", "role": "assistant", "content": "Updated. Invoice by Friday."}]}
```

- **It goes through the normal write path.** Imported content is screened, compared with
  what's known, and each memory is traced to its message (`<source_id>#<id>`). A document
  is external, so what it teaches is held unconfirmed until someone confirms it.
- **The same version again is skipped**, with no LLM call. A new version (a thread with
  new replies) extracts only the messages not imported before.
- **Undo by source:** `POST /imports/revert` with a `source_id` (every version of it) or
  a `kind` (say, everything Gmail taught about the person). It's a dry run unless
  `dry_run` is false. Like any revert, it brings back what the import replaced.
- **Ids must be opaque.** They reach provenance and the audit log, which outlive a
  forget, so never use an email address or a title. Forgetting a user deletes their
  import records. Each import is one `IMPORT` audit entry with ids and counts only.
- `GET /imports?user_id=` lists what was imported.

[`connectors/gmail`](../connectors/gmail/README.md) is the first connector. It's a
command-line tool that imports the threads matching a Gmail search, for the people you
list.

## Connectors

A connector is a program that runs **outside** memory_layer, where its credentials are:
your app, a scheduled script, or a packaged one such as `memory-layer-gmail`. It reads a
source (a mailbox, a folder, a set of web pages) with its own credentials and pushes
what it finds with an API key. memory_layer never holds a connector's OAuth tokens,
passwords, config or sync cursor, and never fetches anything itself: there is no
server-side URL fetching for anyone to point at an internal address.

What the server keeps is a short record per connector, so documents say which
connector brought them and everything a connector taught can be undone at once:

1. `POST /connectors {"user_id": "acme:asha", "type": "gdrive", "name": "Support drive"}`
   (an agent key only within its prefix). `type` is `url`, `gdrive`, `gmail` or your own
   name; `url` and `gdrive` documents are recorded with that source type. The `name` is
   a label kept in history like a reason, so keep personal details out of it.
2. The connector pushes each item with `POST /documents` and `"connector_id"`. The
   connector must be active (409 while paused or disconnected) and the document must
   have the connector's scope (422 otherwise). Use the source's own id as
   `external_id`, so a changed item becomes a new version. When an item disappears at
   the source, `DELETE /documents/{id}`.
3. After each run, `POST /connectors/{id}/sync-runs` with counts (`added`, `updated`,
   `deleted`, `skipped`, `failed`, and the run's times). It becomes a `SYNC_RUN` audit
   entry and the connector's `last_sync`. Only counts are accepted: nothing a connector
   read can reach the audit log through it.

[`connectors/web`](../connectors/web/README.md) (`memory-layer-web`) is one for web
pages: it crawls chosen sites on their own hosts, obeys robots.txt, uploads pages that
changed, deletes pages that answer 404 or 410, and reports each run. Its fetcher refuses
private, loopback and cloud metadata addresses, checked at connect time.

[`connectors/gdrive`](../connectors/gdrive/README.md) (`memory-layer-gdrive`) reads one
Drive folder, read-only: Google Docs and Slides as text, PDF, DOCX, HTML, Markdown and
text files as they are. Later runs read the Drive changes log, and files trashed,
deleted or moved out of the folder are deleted. If the folder itself goes, it stops
instead of deleting everything.

`POST /connectors/{id}/pause` and `/resume` stop and restart a connector's documents.

**Disconnecting.** `POST /connectors/{id}/disconnect` with a `reason` stops a connector
for good: its documents are refused from then on, and what it taught stays. With
`"forget": true` (allowed later too, on a connector already disconnected), everything
it taught is undone and erased in one transaction:

- facts only its documents taught are reverted, so what they replaced comes back, and
  then erased like a forgotten user's memories;
- memories with other sources stay, but its excerpts in their provenance are erased;
- its documents, every version and every chunk become tombstones: never returned, not
  even with `as_of`.

The response is one receipt: `documents_forgotten`, `chunks_forgotten`,
`memories_reverted`, `memories_forgotten`, `memories_restored`, `memories_kept`, and
`audit_seq` and `chain_head`, an anchor for `GET /audit/verify` (one
`CONNECTOR_DISCONNECT` entry closes it). `"dry_run": true` reports the same and changes
nothing. memory_layer holds none of the connector's credentials, so revoke its token
where it runs. `forget` needs a connector with a `user_id` for now: what a connector
scoped only to an agent or session taught can't be selected yet.
Forgetting a user disconnects their connectors (one `CONNECTOR_DISCONNECT` entry each;
the receipt counts `connectors_disconnected`), so nothing more is pushed into a
forgotten user.

## Use it from Claude Desktop or Cursor (MCP)

There are two ways in: the API serves the tools itself at `/mcp`, or a local stdio
server runs beside the agent. Both offer the tools in the table below.

### Remote: the API's own /mcp

The API serves the MCP tools at `/mcp` over streamable HTTP, so an MCP client needs only
a URL and a key; nothing is installed on its machine. Every tool call goes through the
API with the caller's own key: user-prefix limits, sensitive-data denials, rate limits
and the audit log apply as to any other request, and the audit log records the key's
name as the actor.

- URL: `http://localhost:8000/mcp` (or wherever the API runs; use https off your own
  machine, since the key travels in a header).
- `Authorization: Bearer mr_...`: a missing or wrong key gets 401, like the rest of the
  API.
- `X-Memory-Layer-User-Id: me` (or `?user_id=me` on the URL, for clients that take only a
  URL): whose memory this is when a tool call doesn't say. A user the key may not
  touch gets 403 when connecting.
- Each request stands alone (stateless, JSON answers), so it works behind any load
  balancer. Connecting and listing tools don't count against the key's rate limit; each
  tool call counts once.
- With auth off (`MEMORY_LAYER_AUTH_REQUIRED=false`, development only), `/mcp` answers
  only requests whose `Host` and `Origin` are local, so a web page can't reach it by
  rebinding its name to 127.0.0.1.
- `MEMORY_LAYER_MCP_HTTP_ENABLED=false` removes `/mcp`.

Claude Code:

```bash
claude mcp add --transport http memory_layer http://localhost:8000/mcp \
  --header "Authorization: Bearer mr_..." --header "X-Memory-Layer-User-Id: me"
```

Clients configured with JSON (Cursor's `~/.cursor/mcp.json` and others) take a block
like this:

```json
{
  "mcpServers": {
    "memory_layer": {
      "url": "http://localhost:8000/mcp",
      "headers": {
        "Authorization": "Bearer mr_...",
        "X-Memory-Layer-User-Id": "me"
      }
    }
  }
}
```

### Local: the stdio server

The stdio MCP server is a thin client over the HTTP API, so start the API first. It
lives in the client package, as `memory-layer-client-mcp` (`pip install
"memory-layer-client[mcp]"`, nothing else needed); in a checkout of this repository,
`uv run memory-layer-mcp` runs the same server (the dev environment includes the client).
Search results show `source` when a memory didn't come from the user's own words.

| Tool | What it does | API |
| --- | --- | --- |
| `add_memory` | Store what's worth remembering from conversation turns; `project` keeps the facts to one project | `POST /memories/add` |
| `search_memory` | Memories for a query; options `as_of`, `kinds`, `open_items_only`, `turns_k`, `chunks_k` (document passages), `include_history`, `project` | `POST /memories/search` |
| `prefetch_user` | Start-of-conversation brief: open items, facts to check, recent facts; `project` keeps to one project | `GET /scopes/{u}/prefetch` |
| `explain_memory` | Where a memory came from and why it ranked | `GET /memories/{id}/explain` |
| `memory_history` | Every version of a memory and its audit entries | `GET /memories/{id}/history` |
| `confirm_memory` | Settle an unconfirmed or conflicted fact on the user's word | `POST /memories/{id}/confirm` |
| `reject_memory` | Mark an unconfirmed fact as misheard | `POST /memories/{id}/reject` |
| `close_item` | Mark a commitment done or a complaint resolved | `POST /memories/{id}/close` |
| `get_profile` | The user's profile card, each line citing its memories | `GET /scopes/{u}/profile` |
| `refresh_profile` | Rebuild the profile card (one LLM call) | `POST /scopes/{u}/profile/refresh` |
| `audit_entries` | What the audit log records about the user, newest first | `GET /audit/entries` |
| `verify_audit` | Recompute the hash chain; with a receipt's anchor, prove it's still on record | `GET /audit/verify` |
| `revert_sources` | Undo what a bad source taught (sessions, messages, `document_ids`, times, trust); a dry run unless `dry_run` is false (opt-in, see below) | `POST /scopes/{u}/revert` |
| `forget_user` | Erase everything about the user and return a receipt (opt-in, see below) | `POST /scopes/{u}/forget` |
| `add_document` | Store a document's text; facts from it are held unconfirmed | `POST /documents` |
| `list_documents` | The user's documents with versions, chunks and facts learned | `GET /documents` |
| `disconnect_connector` | Stop a connector, with `forget` erasing what it taught; a dry run unless `dry_run` is false (opt-in, see below) | `POST /connectors/{id}/disconnect` |

Claude Desktop: add this to `claude_desktop_config.json` (Settings → Developer → Edit
Config). Cursor: the same block goes in `~/.cursor/mcp.json`.

```json
{
  "mcpServers": {
    "memory_layer": {
      "command": "/opt/homebrew/bin/uv",
      "args": ["--directory", "/absolute/path/to/memory_layer", "run", "memory-layer-mcp"],
      "env": {
        "MEMORY_LAYER_API_URL": "http://localhost:8000",
        "MEMORY_LAYER_API_KEY": "mr_...",
        "MEMORY_LAYER_MCP_USER_ID": "me"
      }
    }
  }
}
```

- Use the full path to `uv` (`which uv`): desktop apps don't see your shell's `PATH`.
- `MEMORY_LAYER_MCP_USER_ID` is whose memory this is when a tool call doesn't say.
  Fine for a personal assistant; a multi-user agent should pass `user_id` explicitly.
- What the tools save is stored at no more than `agent` trust
  (`MEMORY_LAYER_MCP_TRUST`; see [the threat model](threat-model.md)), whatever role the
  agent gives a turn, so it shows as "from agent" in recall and the session brief.
  Text the agent read should go in with role `tool`, which holds it unconfirmed.
- `forget_user`, `revert_sources` and `disconnect_connector` are only offered when
  the server (or the stdio shim) sets `MEMORY_LAYER_MCP_DESTRUCTIVE_TOOLS=true`: text an
  agent reads could talk it into calling them. Without it the agent tells the user an
  admin does these through the API or console. They also need a key made with
  `--access erase`: new agent keys write but don't erase. When offered, they and `confirm_memory`
  are marked destructive, so clients ask before running them. `revert_sources` also refuses to run without naming its sources.
- Tools only read or change what the API key allows: an agent key reaches only users
  under its prefix, and `verify_audit` works with any key.

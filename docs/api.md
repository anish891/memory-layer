# HTTP API and keys

Part of the [memory_layer docs](../README.md#documentation).

## API

| Method | Path | What it does |
| --- | --- | --- |
| POST | `/memories/add` | Extract facts from messages (or take facts you extracted) and reconcile them with stored memories; `project` tags them with a project and compares them only within it. Up to 500 messages and 200,000 characters in all, read in extraction windows (see [Long conversations](how-it-works.md#how-add-decides)). With an `Idempotency-Key` header, a retry with the same key and body gets the first answer (`Idempotent-Replayed: true`) instead of extracting again; 409 while the first is still running, 422 for the same key with another body; kept 24 hours per API key |
| POST | `/memories/search` | Rank memories for a query (every hit carries its score breakdown), or list them by filters without one; `turns_k` and `chunks_k` add the closest conversation turns and document chunks; `project` keeps to one project's memories and untagged ones |
| POST | `/memories/batch-search` | Several named searches or listings in one round trip |
| POST | `/memories/{id}/forget` | Forget one memory instead of the whole user: it and its versions (`versions: "this"` for only this one, e.g. a corrected fact's old wording), the observations drawn from them, and the messages they came from (`sources: false` to keep those). Returns a receipt; needs `erase` access |
| POST | `/memories/{id}/confirm` | Confirm an unconfirmed fact (applies any change it was holding), or settle a conflict in favour of this memory |
| POST | `/memories/{id}/release` | Admin keys only: release a quarantined fact after review. It is compared with current memories first (an LLM call), so it merges into a memory it repeats or replaces one it changes |
| POST | `/memories/{id}/reject` | Discard a misheard or quarantined fact; the earlier belief stays |
| PATCH | `/memories/{id}` | Change a memory's metadata or expiry (audited by key name; text changes go through add) |
| POST | `/memories/{id}/close` | Close a commitment (done) or a complaint (resolved), with an optional note |
| GET | `/memories/{id}/explain` | Sources (for a fact learned from a document: its document, version and offsets), lineage, conflicts, and the breakdown from the last time it ranked |
| GET | `/memories/{id}/history` | Every version of the memory, every audit entry that changed them, and the newest `?accesses=` (20, at most 500) searches that returned them; `more_accesses` says if older ones were left out |
| GET | `/scopes` | Users with current memories, most recently active first, with counts and how many wait for review (an agent key sees its own users) |
| GET | `/scopes/{user_id}/prefetch` | The same for a known user id; `?project=` keeps to one project's memories and untagged ones |
| GET | `/scopes/{user_id}/turns` | The conversation as kept (after screening), oldest first, each message with the memories it led to; audited as a read |
| GET | `/scopes/{user_id}/export` | Everything stored about the user, for an access or portability request: JSON Lines (a header, one line per row of every table, an `end` line of counts); admin keys only, `?reason=` required, audited as `EXPORT` |
| POST | `/sessions/{session_id}/forget` | Forget what a session stored with no user id (an anonymous chat, a call before the caller was identified): its memories, turns, documents and connectors; `agent_id` for one agent's rows only. Admin keys; returns a receipt |
| POST | `/scopes/{user_id}/forget` | Erase a user's memories, turns and documents and return a forget receipt |
| POST | `/scopes/{user_id}/revert` | Undo what some sources taught (poisoned document by `document_ids`, session, time window, trust tier) |
| GET | `/scopes/{user_id}/profile` | The user's profile card, each line citing its memories |
| POST | `/scopes/{user_id}/profile/refresh` | Rewrite the profile from current memories (LLM) |
| POST | `/scopes/{user_id}/reflect` | Derive observations from several memories together (LLM) |
| POST | `/imports` | Import one version of a source about a user (an email thread, a page, a file), through the normal write path; the same version again is skipped. `?wait=false`: 202 with a job, imported in the background |
| GET | `/imports` | What was imported about a user, newest first: ids, versions and counts |
| POST | `/imports/revert` | Undo what one source, or every source of a kind, taught about a user (a dry run unless `dry_run` is false) |
| POST | `/documents` | Ingest one document: JSON `{"text": ...}`, or a multipart `file` (text, Markdown, HTML, PDF, DOCX). Versioned by content; chunks screened by the write policy and for sensitive data; facts learned from the chunks unless `extract_facts` is false (see [Documents](how-it-works.md#documents)). `?wait=false`: 202 with a job (`GET /jobs/{id}`), ingested in the background |
| GET | `/documents?user_id=` | A user's documents, newest change first: latest version, chunk counts, memories learned from them; audited as a read |
| DELETE | `/documents/{id}` | Delete a document: its chunks stop being returned, facts it alone taught are reverted (what they replaced comes back), facts with other sources stay; returns a receipt (see [Documents](how-it-works.md#documents)) |
| GET | `/documents/{id}` | A document's versions, chunk ids and offsets (never their text) and its audit entries; audited as a read |
| POST | `/connectors` | Record a connector (an outside program that pushes documents with its `connector_id`); no credentials are kept |
| GET | `/connectors?user_id=` | A user's connectors: status, last sync and document counts |
| GET | `/connectors/{id}` | One connector |
| POST | `/connectors/{id}/pause` | Refuse its documents (409) until resumed |
| POST | `/connectors/{id}/resume` | Accept its documents again |
| POST | `/connectors/{id}/disconnect` | Stop a connector; with `forget`, undo and erase everything it taught, returning one receipt |
| POST | `/connectors/{id}/sync-runs` | Report what a run did, as counts (a `SYNC_RUN` audit entry) |
| POST | `/audit/events` | Add your app's own event (`APP_*`, e.g. `APP_CONSENT`) to the hash-chained log |
| GET | `/audit/entries?user_id=` | Newest first: what the log records about one user, optionally one action |
| GET | `/audit/verify` | Recompute the hash chain and report the first break; optionally check a receipt. One full check at a time per process; a recent passing one is reused for 5 minutes, plus what was added since (`full_check_at`) |
| POST | `/hooks/session-start` | For coding agents' session-start hooks: the user's brief (as `prefetch`) in the agent's hook output format; the user is the `X-Memory-Layer-User-Id` header, and `X-Memory-Layer-Project` limits it to one project's memories and untagged ones (see [Hooks](integrations.md#hooks-automatic-memory-in-claude-code)) |
| POST | `/hooks/prompt` | For prompt hooks: the three memories closest to the prompt, in hook output format |
| POST | `/hooks/prompt/save` | For prompt hooks: keep the prompt as a user turn and learn its facts after answering (202; counts against the LLM rate limit); with `X-Memory-Layer-Project`, the facts are tagged with the project and compared only within it |
| GET | `/jobs/{job_id}` | A background job (`POST /documents?wait=false`, `POST /imports?wait=false`, hook saves): `queued`, `running`, `done` with the result the request would have returned, `failed` with the error, or `cancelled` |
| GET | `/health`, `/health/ready` | Liveness; Postgres reachable and migrated (503 if not), and `model`: whether the embedding model is loaded (`ok`, `loading`, `failed`, `not loaded`), which never makes it 503 |
| GET | `/metrics` | This process's counters in Prometheus text format (requests by route and status, durations, LLM calls by outcome, facts not written, audit log length); admin keys only |
| GET | `/inspect` | Read-only inspector page (see [Inspector](integrations.md#inspector)) |

**Paging.** `GET /scopes`, `/scopes/{user_id}/turns`, `/documents` and `/audit/entries`
stop at their `limit`. When a page may have more, the response has an `X-Next-Cursor`
header (and `next_cursor` in the `/scopes` and turns bodies); send it back as
`?cursor=` for the next page, keeping the other parameters. A cursor is opaque; one this
server didn't make is a 422.

**Times.** Every time the API accepts (`observed_at`, `as_of`, `valid_at`,
`expires_at`, sync-run times) may carry an offset, which is kept. A time with none is
taken as UTC. Times the API returns always carry one. Extraction resolves "yesterday"
and due dates from a message's own timestamp, or else from today in
`MEMORY_LAYER_TIMEZONE` (the server's zone if unset).

A ranked search that names no `user_id` (only an agent or a session) ranks across every
user the key can reach, so it counts against the tighter per-key limit for LLM calls.

Interactive docs at `localhost:8000/docs`. Every endpoint except `/health` and
`/health/ready` needs an API key (see [API keys](#api-keys)).

## API keys

```bash
uv run python -m memory_layer.keys create --name ops --admin
uv run python -m memory_layer.keys create --name supportbot --user-prefix supportbot:
uv run python -m memory_layer.keys create --name billing --user-prefix acme: --deny-sensitivity health
uv run python -m memory_layer.keys create --name dashboard --user-prefix acme: --access read --expires-in 90
uv run python -m memory_layer.keys create --name privacy-desk --user-prefix acme: --access erase
uv run python -m memory_layer.keys list
uv run python -m memory_layer.keys revoke <key id>
```

Send a key as `Authorization: Bearer mr_<id>_<secret>`. Keys are managed only with
this command, never over HTTP, and printed once: only a SHA-256 of the secret is
stored, so a database dump doesn't contain working keys.

| Key | May touch |
| --- | --- |
| admin (`--admin`) | Everything |
| agent (`--user-prefix P`) | `P` must end with `:`, `-`, `_` or `/` (so `acme:` doesn't also cover `acmecorp`) and can't be only hex digits and dashes (it could match a user id that is a bare UUID). Only user ids starting with `P`: searching, adding, prefetching and forgetting for those users, and memories they own. Another user's memory answers 404, so a key can't learn which ids exist. A search or batch search that names no user (e.g. `{"agent_id": "supportbot", "kinds": ["commitment"]}`, a sweep across users) is allowed and returns only `P` users' memories. Writes, prefetch and forget must name a user; app events about no one need an admin key. |

**Access level** (`--access`), checked for every request before anything else runs:

| Level | May |
| --- | --- |
| `read` | Search, list, prefetch, explain, history, profiles, turns, documents, imports, connectors, the audit log, and the hooks that recall |
| `write` | Also add memories, confirm, reject, close, edit metadata, add documents, import, manage connectors, record events, refresh profiles, reflect. **The default for agent keys.** |
| `erase` | Also forget, revert, revert imports, delete documents, disconnect connectors. Admin keys always have it; an agent key only when made with `--access erase` |

A key below what a route needs gets 403, saying which level it needs. So an agent key
that leaks can read and add to its users' memories, but can't wipe them: make the key
that handles erasure requests separately, with `--access erase`. Keys made before
access levels existed keep everything they could do (`erase`). `--expires-in DAYS`
makes a key stop working after that many days, answering 401 as a revoked key does;
`keys list` shows each key's level and expiry. `--trust-ceiling agent` (or
`external`) caps the trust the key's adds and imports may claim: without it, a message
with `role: "user"` is stored as the person's own words. Give one to any key that relays
text it doesn't vouch for ([trust tiers](safety.md#memory-poisoning-trust-quarantine-and-revert)).

- The audit log records which key acted: the actor is the key's name, plus any
  `actor` label the request gives (`supportbot/call-agent-7`).
- Creating and revoking keys are audit entries too (`KEY_CREATE`, `KEY_REVOKE`).
- Prefixes match literally: `caller_` matches `caller_1` but not `callerX1`.
- Access entries are filed under the user who owns each returned memory, so a sweep
  across users still shows up in each user's audit trail.
- `/audit/verify` works with any key: its report holds no personal data.
- `--deny-sensitivity health` (any of `payment_card`, `aadhaar`, `pan`, `health`, comma
  separated) makes a category unreadable to the key whatever it asks: searches, batch
  searches and their turns leave it out, prefetch skips it, profile lines carrying it are
  dropped, and such a memory answers 404 to explain, history, confirm and the rest.
  Explain withholds a source excerpt that mentions the category, and leaves out related
  versions that carry it. See [Sensitive data](safety.md#sensitive-data-cards-aadhaar-pan-health).
- `MEMORY_LAYER_AUTH_REQUIRED=false` turns all of this off. Use it only for local
  development: then anyone who can reach the API can read and forget anything.

**Rate limits.** Each key may make 600 requests a minute
(`MEMORY_LAYER_RATE_LIMIT_PER_MINUTE`). Of those, 30 may call the LLM: add, profile
refresh and reflect (`MEMORY_LAYER_LLM_RATE_LIMIT_PER_MINUTE`). That way a leaked key or
a looping agent can't run up the LLM bill. Over the limit, the API answers 429 with
`Retry-After`, and the clients raise `RateLimitError`. Up to a minute's worth of requests
can arrive at once; after that the allowance refills steadily. With auth off, the limit
applies per client address. `0` turns a limit off. Counts are kept in each API process:
with several workers, divide the limits by the number of workers, or limit at a proxy.
Health checks are never limited. Requests with a missing or wrong key are counted per
client address: after 30 in a minute (`MEMORY_LAYER_AUTH_FAILURES_PER_MINUTE`) they get 429
instead of 401. Requests with a valid key are never counted or refused by that limit.

**LLM time and concurrency.** One request's LLM work (every call, retry and wait for a
throttled provider) may take at most `MEMORY_LAYER_LLM_REQUEST_BUDGET_SECONDS` (300).
Past it the request stops and says so: an add keeps the facts it already wrote and lists
the rest under `failed` (or answers 502 if it wrote none), and a document leaves its
unread chunks for the next send. Keep the budget under your proxy's timeout. At most
`MEMORY_LAYER_LLM_MAX_CONCURRENT_REQUESTS` (8) requests that call the LLM run at once in
each API process; another gets 503 with `Retry-After` at once, so slow LLM calls can't
take the threads search and health checks need.

**Request size.** Bodies over 16 MiB get 413 before they are read
(`MEMORY_LAYER_MAX_REQUEST_BYTES`). That fits the largest valid add in plain text; raise it
if you send many long non-ASCII messages at once (JSON may escape each such character as
six bytes). Text may not contain NUL characters, and numbers must fit in 64 bits:
otherwise 422. User ids are at most 200 characters; one containing `/` goes in a URL
percent-encoded (`acme%2F123`), which both clients do.

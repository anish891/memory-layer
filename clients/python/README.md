# memory-layer-client

Python client for [memory_layer](https://github.com/anish891/memory-layer), a self-hosted
memory layer for AI agents. Every memory has a source, a version history and a score
breakdown, every read and write lands in a tamper-evident audit log, and forgetting a
user comes with a receipt.

This package only talks to a running memory_layer server over HTTP. It depends on httpx and
pydantic and nothing else, so it doesn't pull in PyTorch or a database driver.

```bash
pip install memory-layer-client
```

Not on PyPI yet: until it is, install from a checkout of the repository with
`pip install ./clients/python`.

Python 3.10 or newer. You need a memory_layer server and an API key: see the
[quickstart](https://github.com/anish891/memory-layer#60-second-quickstart).

## Quickstart

```python
from memory_layer_client import MemoryLayer

client = MemoryLayer(api_key="mr_...", base_url="http://localhost:8000")
# Or set MEMORY_LAYER_API_KEY and MEMORY_LAYER_API_URL and call MemoryLayer().

client.add(
    [
        {"role": "user", "content": "I moved to Pune last month."},
        {"role": "assistant", "content": "Nice! How are you finding it?"},
    ],
    user_id="asha",
)

result = client.search("where does she live", user_id="asha", k=5)
for hit in result.hits:
    print(hit.memory.text, hit.breakdown.score)

# Why is this believed? The messages it came from, earlier versions, conflicts.
why = client.explain(result.hits[0].memory.id)
print(why.sources[0].source_excerpt)
```

A string is one user turn: `client.add("I'm vegetarian.", user_id="asha")`.

## Async

```python
from memory_layer_client import AsyncMemoryLayer

async with AsyncMemoryLayer() as client:
    await client.add("I'm vegetarian.", user_id="asha")
    result = await client.search("food preferences", user_id="asha")
```

The two clients have the same methods.

## What you can call

| Method | What it does |
| --- | --- |
| `add(messages, user_id=..., observed_at=None, idempotency_key=None)` | Extract facts and reconcile them with stored memories (NEW, DUPLICATE, REFINES, CONTRADICTS); `observed_at` dates an imported past conversation; send the same `idempotency_key` when retrying an add to get the first answer instead of a second extraction |
| `add_facts(facts, user_id=...)` | Store facts you extracted yourself; they're still reconciled |
| `search(query, user_id=..., k=10, turns_k=0, chunks_k=0, kinds=..., metadata=..., where=...)` | Ranked memories with score breakdowns, plus the closest conversation turns (`turns_k`) and document chunks (`chunks_k`, in `result.chunks`) |
| `list_memories(user_id=..., where=..., order_by="created_at" or "due_at")` | Filter without ranking |
| `batch_search({"name": {...}, ...})` | Several searches in one round trip |
| `explain(memory_id)` / `history(memory_id, accesses=None)` | Provenance and lineage / every version, every change, and the newest searches that returned it |
| `confirm(id)` / `reject(id)` | Confirm or discard an unconfirmed fact (`reject` also discards a quarantined one); `confirm` also settles a conflict |
| `release(id)` | Admin keys only: release a quarantined fact after review (compared with current memories first) |
| `update(id, metadata=..., expires_at=...)` | Change metadata or expiry (`expires_at=None` clears it) |
| `close_item(id, note=...)` | Close a commitment or complaint |
| `import_source(user_id, source_id=, kind=, version=, messages=/document=, observed_at=)` | Import one version of an email thread, page or file; the same version again is skipped |
| `imports(user_id, kind=, source_id=)` / `revert_imports(user_id, reason=, source_id=/kind=, dry_run=True)` | What was imported; undo what a source or a whole kind taught |
| `users(contains=, limit=)` | Users with current memories, newest activity first (an agent key sees its own) |
| `turns(user_id, limit=200)` | The conversation as kept after screening, oldest first, each message with the memories it led to; for reviewers, audited as a read |
| `prefetch(user_id)` | What an agent should know at conversation start |
| `job(job_id)` | A background job (a document or import sent with `?wait=false`, a hook save): status, and the result once done |
| `export(user_id, reason=...)` | Everything stored about a user (admin keys; audited), streamed as dicts: a header, one per stored row, an `end` line with counts |
| `forget(user_id, reason=...)` | Erase a user; returns a `ForgetReceipt` |
| `forget_session(session_id, reason=..., agent_id=None)` | Erase what a session stored with no user id (admin keys); returns a `SessionForgetReceipt` |
| `forget_memory(memory_id, reason=..., versions="all", sources=True)` | Erase one memory, its versions, what was drawn from it and the messages it came from; returns a `MemoryForgetReceipt` |
| `revert(user_id, reason=..., source_message_ids=..., session_id=..., since=..., until=..., trust=..., document_ids=..., dry_run=False)` | Undo what poisoned sources (or documents) taught; restores what they replaced |
| `add_document(text or path=/data=+filename=, user_id=..., title=, external_id=, connector_id=, extract_facts=True)` | Give memory_layer a document (text, Markdown, HTML, PDF, DOCX): versioned by content, cut into searchable chunks, facts learned from it held unconfirmed |
| `documents(user_id)` / `document(id)` / `delete_document(id, reason=, dry_run=False)` | A user's documents / one document's versions and chunk offsets / delete it, reverting what it alone taught (returns a receipt) |
| `create_connector(type, name, user_id=...)` / `connectors(user_id)` / `connector(id)` | Record an outside connector (it keeps its own credentials) and read it back |
| `pause_connector(id)` / `resume_connector(id)` / `report_sync_run(id, started_at=, finished_at=, added=, ...)` | Stop and restart a connector's documents; record what a run did, as counts |
| `disconnect_connector(id, reason=, forget=False, dry_run=False)` | Stop a connector; with `forget`, undo and erase everything it taught, with one receipt |
| `profile(user_id)` / `refresh_profile(user_id)` | The stored user summary / rebuild it with the LLM |
| `reflect(user_id)` | Derive observations from several memories (uses the LLM) |
| `health()` | Server status and version |
| `verify_audit(receipt)` | Recompute the hash chain and check the receipt is still in it |
| `record_event("APP_CONSENT", actor=..., user_id=...)` / `audit_entries(user_id)` | Your own events in the same log |

Responses are pydantic models (`memory_layer_client.types`) that accept fields they don't
know, so a newer server won't break an older client.

`users`, `turns`, `documents` and `audit_entries` stop at their `limit`. Each result has
`next_cursor` (on `documents` and `audit_entries`, still a plain list); pass it back as
`cursor=` for the next page. It is `None` on the last one:

```python
page = client.audit_entries("asha")
while page.next_cursor:
    page = client.audit_entries("asha", cursor=page.next_cursor)
```

## Forgetting, with proof

```python
receipt = client.forget("asha", reason="erasure request, ticket 4411")
print(receipt.memories_forgotten, receipt.turns_forgotten)

# Later, e.g. during an audit: the chain is intact and still contains the erasure.
report = client.verify_audit(receipt)
assert report.ok and report.anchor.matches
```

Store the receipt outside memory_layer. The reason stays in the log for good, so describe
the request, not the person.

## Errors

Every error is a `MemoryLayerError`. When the server answers with an error status you get an
`APIStatusError` subclass carrying `status_code` and `detail`:

| Status | Exception |
| --- | --- |
| 401 | `AuthenticationError` |
| 403 | `PermissionDeniedError` |
| 404 | `NotFoundError` (also for another user's memory, so ids don't leak) |
| 409 | `ConflictError` |
| 422 | `InvalidRequestError` |
| 429 | `RateLimitError` (`retry_after` says how many seconds to wait) |
| 502 | `UpstreamError` (the server's LLM provider failed, often a free model's rate limit) |
| 503 | `ServiceUnavailableError` |

`APIConnectionError` means the server couldn't be reached. The client retries a request
only when the connection failed before anything was sent (`max_retries=2` by default), so a
retry can't store the same conversation twice. The default timeout is 120 s because `add`
waits on the server's LLM. Both can be changed:

```python
client = MemoryLayer(timeout=30, max_retries=0)
```

You can also pass your own `httpx.Client` (or `httpx.AsyncClient`) as `http_client`, for
proxies or custom TLS.

## License

Apache License 2.0. See [LICENSE](LICENSE).

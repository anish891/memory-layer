# How memory_layer works

Part of the [memory_layer docs](../README.md#documentation).

## Architecture

```mermaid
flowchart LR
    agent[Your agent] -- HTTP --> api
    desktop[Claude Desktop / Cursor] -- MCP stdio --> mcp[memory-layer-mcp]
    mcp -- HTTP --> api[FastAPI service]

    api --> write[Write path<br/>extract, compare, reconcile]
    api --> read[Read path<br/>embed, rank, log access]
    api --> forget[Forget<br/>tombstones + receipt]

    write -- extract / classify --> llm[(LLM<br/>OpenRouter, Bedrock or Ollama)]
    write --> emb[bge-small-en-v1.5<br/>local, CPU]
    read --> emb

    write --> pg[(Postgres + pgvector<br/>memories, provenance,<br/>hash-chained audit_log)]
    read --> pg
    forget --> pg

    write -.-> kg[(Neo4j entity graph<br/>optional, rebuildable)]
    read -.-> kg
    forget -.-> kg
```

One API process owns the database, the embedding model and the LLM key. The MCP server
is a thin client over it, so it starts instantly when a desktop app launches it.

## How `add` decides

1. An LLM extracts atomic facts, each with a confidence and the id of the message it
   came from. Facts below `MEMORY_LAYER_MIN_FACT_CONFIDENCE` (default 0.5), or citing a message that wasn't
   sent, are dropped. Messages can carry a timestamp so "yesterday" becomes a date.
2. Each fact is compared with the 5 nearest current memories of the same user (or
   agent), across sessions, and an LLM labels the relationship:

| Relation | What happens |
| --- | --- |
| NEW | New memory. |
| DUPLICATE | No new row. The existing memory's confidence goes up (`1 - (1-a)(1-b)`) and the new source is added to its provenance. A fact from a message it already came from (a retried `add`) changes nothing: messages sent without an `id` get one made from their text, position and scope, so a retry is recognised either way. A fact from tool output or a document is added as a source but doesn't raise the confidence of a memory a person or agent taught. |
| REFINES | New version linked to the old one. The old one is marked `superseded` and its validity window is closed. |
| CONTRADICTS | Old window closed, new memory inserted. If the new fact is an **update** (a change since the old one was true, such as "moved to Mumbai", or an explicit correction), the newer one wins and the old one is `superseded`. Otherwise, if the two confidences are within 0.15, both are marked `conflicted` for a person to settle, as with two different birthdays. Facts sent with `on_contradiction: "replace"` always win. |

Nothing is deleted. Each fact's memory row, provenance and audit entries are written in
one transaction. LLM calls happen outside transactions, so a slow model doesn't hold
database locks. Prompt versions are stored with every memory.

**Long conversations.** The messages (turns) are stored before extraction, so if
extraction fails, what was said is still kept and searchable, and a retry stores it
once. Extraction reads the messages in windows of about
`MEMORY_LAYER_EXTRACTION_WINDOW_CHARS` (24,000 characters, roughly 6,000 tokens), one
call each, because a whole long thread in one prompt asks for more facts than one reply
can hold, and a reply cut off mid-way fails. Each window after the first starts with
the previous window's last message, for context. Facts cited to that repeated message
are dropped, because the earlier window already read it. One add or import takes at
most 200,000 characters of messages (422 above that): send a longer conversation as
several adds.

## How `search` ranks

```
score = 0.45·cosine + 0.25·keyword + 0.05·entity + 0.1·recency + 0.1·confidence + 0.05·graph
```

- **cosine**: similarity between the query and the memory, clamped to 0..1.
- **keyword**: the share of the query's words found in the memory (Postgres full-text,
  stemmed, stop words dropped), each word weighted by how rare it is among the user's
  memories (BM25's idf). Catches names, places, dates and ids that embeddings blur.
- **entity**: the share of the people, places and things the query names that the
  memory also names, weighted the same way.
- **recency**: halves every 30 days since the memory was created or last returned.
- **confidence**: from extraction, raised when duplicates corroborate it.
- **graph**: how rare an entity is that the memory shares with one of the 3 best text
  matches (half that if the entities only co-occur), 0..1. Always 0 with the graph
  off. See [Entity graph](#entity-graph).

Every hit's breakdown reports all six signals (seven with [reranking](#optional-reranking)),
so a score can be recomputed by hand.

**Why these weights (v0.5).** Until v0.4 the formula was 0.6 cosine, 0.2 recency, 0.1
confidence, 0.1 graph, with no keyword signal. `evaluation/retrieval_recall.py` measures,
with no LLM calls, how often the turns a LoCoMo question's answer comes from are among
what search returns (memories' sources plus 10 turns). Adding keyword and entity signals,
and a 0.25 keyword weight for stored turns (`MEMORY_LAYER_TURN_KEYWORD_WEIGHT`):

| Evidence found in what search returns | v0.4 ranking | v0.5 ranking |
| --- | --- | --- |
| LoCoMo `conv-41` | 76.5% | 84.5% |
| LoCoMo `conv-30` | 77.7% | 84.0% |

The weights were chosen on these two conversations, so they are now tuning data; the
other eight are the test. Most of the gain is from turns (65 to 77% on `conv-41`);
memories alone moved about 2 points. If you set custom weights, note that all six must
still sum to 1 (`MEMORY_LAYER_SCORE_WEIGHTS__COSINE`, `__KEYWORD`, `__ENTITY`, `__RECENCY`,
`__CONFIDENCE`, `__GRAPH`).

The 50 nearest memories by embedding, plus every memory containing one of the query's
rare words or entities (found through GIN indexes), are re-ranked with the full formula. "Nearest"
is exact, not approximate: the scope's memories are picked first, then ranked by true
distance. An approximate index scan across all users, filtered afterwards, was found
to occasionally miss a user's own memories (which means missed duplicates and
contradictions). Exact ranking took 3.7 ms p95 for a user with 2,000 memories and
26 ms for one with 20,000, with 50,000 other users' memories in the table. Keyword and
entity matching add to that: at 20,000 memories, in a worst case where every query
word is common, search went from 32 to about 54 ms p50. Weights,
pool size and half-life are settings. By default only current beliefs are searched:
`active` or `conflicted` (flagged in the result), inside their validity window.
`include_history: true` adds superseded versions. Unconfirmed facts are included by
default, flagged by their `status`, so an agent can ask about them
(`include_unconfirmed: false` leaves them out). Forgotten and expired memories never
appear.

### Optional reranking

`MEMORY_LAYER_RERANK_MODEL` names a cross-encoder (for example
`cross-encoder/ms-marco-MiniLM-L-6-v2`, about 90 MB, downloaded on first search; it was
trained on MS MARCO, whose terms limit that dataset to non-commercial research, so check
a model's training data before commercial use: BAAI's bge-reranker models are an
alternative) that
reads the query and each of the formula's best candidates together and scores how
relevant it is, 0..1. That score is a seventh signal, `rerank`, in every breakdown and
audit entry, weighted by `MEMORY_LAYER_SCORE_WEIGHTS__RERANK`, so scores can still be
recomputed by hand. Its weight comes out of the others (they must still sum to 1). Only
the best `MEMORY_LAYER_RERANK_CANDIDATES` (default 30, at most 200) are re-scored,
whatever `k` is: a search for more returns the rest after them in the formula's order,
with `rerank` 0, so a large `k` doesn't multiply the model's work. Turns are re-scored
too when `MEMORY_LAYER_TURN_RERANK_WEIGHT` is above 0, as (1 - w) × their own score +
w × rerank, on the same "(when) who: what" text they were embedded as, and capped the
same way. Document chunks are not re-ranked. Off by default.

If the model can't be loaded (no network, a wrong name), searches still answer, ranked
by the formula alone with `rerank` 0. The failure is logged once, and loading is tried
again after five minutes rather than on every search. The default embedding model and
the suggested cross-encoder are loaded at a pinned Hugging Face revision, so their files
can't change under a running deployment. `MEMORY_LAYER_EMBEDDING_REVISION` and
`MEMORY_LAYER_RERANK_REVISION` pin any other model.

The cross-encoder runs on the API's CPU. A request that would have it score more than
100 (query, text) pairs, such as a batch-search with several queries (each up to 30
memories and 30 turns), counts against the per-key limit for expensive requests
(`MEMORY_LAYER_LLM_RATE_LIMIT_PER_MINUTE`), like an LLM call; one search with the defaults
doesn't.

Measured with `evaluation/retrieval_recall.py` on the `locomo-v5` database (no LLM
calls). Weights `cosine=0.2, rerank=0.25` (the rest unchanged) and turn weight 0.3 were
picked on `conv-30` and `conv-41`; the table is the other eight conversations:

| Evidence found in what search returns | Formula only | With reranking |
| --- | --- | --- |
| Memories' sources (10 memories) | 55.8% | 56.8% |
| Turns (10 turns) | 67.1% | 71.6% |
| Both | 78.1% | 81.2% |

Most of the gain is in turns. Recall and speed trade against each other: every
setting that made search faster also found less (the eight held-out conversations;
search time for 120 questions on a laptop CPU):

| Setup | Evidence found (both) | Search p50 / p95 |
| --- | --- | --- |
| Off | 78.1% | 13 / 16 ms |
| Memories and turns, 30 candidates | 81.2% | 138 / 159 ms |
| Turns only (weight 0.3), 30 candidates | 80.5% | 103 / 119 ms |
| Turns only (weight 0.3), 15 candidates | 79.3% | 61 / 71 ms |

Running the same model through ONNX Runtime, plain or int8-quantized, found exactly
the same evidence but was no faster on an Apple-silicon CPU (64 ms p50 against 60 ms
for 15 candidates), and 4 times slower when onnxruntime chose Core ML on its own, so
it isn't offered. It is off by default because of the cost and because it has not yet
been measured on answers (a full answer-and-judge run), only on retrieval. Showing a turn's speaker and date to the
cross-encoder mattered: with the message text alone, turn recall on the tuning
conversations fell from 76.3% to 72.5%; with them it rose to 78.1%.

Filters, all optional and combinable: `kinds`, `metadata` (JSON containment, e.g.
`{"status": "open"}`), `where` (conditions with operators, below), `open_items_only`,
`trust` (e.g. `["user"]`), `include_quarantined` (admin keys only), and the scope fields.

**`where`** filters on metadata keys with operators `eq`, `ne`, `gt`, `gte`, `lt`, `lte`,
`in`, `nin`, `contains`, `icontains` and `exists`, combined with `and`, `or` and `not`. A
plain value means `eq`, several keys must all hold, and a dotted key (`customer.tier`)
reaches into nested objects:

```json
{"where": {"priority": {"gte": 2},
           "or": [{"status": "open"}, {"due_at": {"lt": "2027-01-01"}}],
           "not": {"tags": {"contains": "test"}}}}
```

Values compare as JSON. A number only matches numbers and a string only strings, so a
memory whose priority is `"high"` is skipped by `{"gte": 2}` instead of failing the
query. ISO 8601 dates written the same way (e.g. all UTC) sort correctly as strings.
`ne` and `nin` also match memories without the key. `contains` is a substring for
strings and an element for arrays. Keys and values are always bound parameters, never
SQL. A filter is limited to 5 levels of nesting, 50 conditions, and 100 values per
`in` list. A malformed filter is a 422 that names the problem.

**`as_of`** (a timestamp) answers "what did we believe then?": memories recorded by then
whose validity window covered that moment, including versions replaced since, and turns
said by then. These are belief windows, not a status history: a memory later rejected,
reverted or quarantined is left out.

**`valid_at`** (a timestamp) answers "what was true then?", by when each fact was said,
whatever memory_layer learned it: for imported history, an email from March 2023 is found
with `valid_at` in April 2023 even if it was imported today, where `as_of` would not
find it (memory_layer didn't know it yet). The two can be combined.

**Conversation turns.** `add` also keeps the messages it was given (set
`MEMORY_LAYER_KEEP_TURNS=false` to turn this off; facts sent with `facts` have no turns).
A message sent again with the same id and text, for the same user, agent and session,
is kept once.
Extraction keeps facts and drops episodes, such as what someone made last weekend or
how they felt about it, and later questions often ask about exactly those. A search with
`"turns_k": 10` also returns the 10 stored turns closest to the query, in `turns`, next
to the ranked memories. Turns stay in their scope and follow agent keys' user prefix.
Off by default, so existing clients get the same response as before. One `ACCESS`
entry lists the returned turn ids, never their text.

**Document chunks.** `"chunks_k": 5` also returns the 5 [document](#documents) chunks
closest to the query, in `chunks`: each with its document id, version, title, heading,
text, offsets into the version and a score breakdown. They are ranked with the same
formula as memories and their own weights (`MEMORY_LAYER_CHUNK_SCORE_WEIGHTS__*`; defaults
cosine 0.65, keyword 0.3, recency 0.05). A chunk's confidence is 1.0 and it has no
entity or graph signal; recency counts from when its version became current, since
reading a chunk doesn't mark it used. These weights are not tuned yet: the document
evaluation is where they get measured. Candidates are found as for memories, exactly
within the scope. The filters that apply to chunks are the scope (and an agent key's
prefix), `trust`, `sensitivity`, `exclude_sensitivity` (and the key's deny list),
`include_quarantined` (admin keys) and `as_of`, which returns the chunks of the version
current then; `kinds`, `metadata`, `where`, `open_items_only`, `include_history` and
`valid_at` are about memories. Superseded, quarantined, reverted and forgotten chunks
are left out. Without `chunks_k` the response has no `chunks` key at all, exactly as
before documents existed. `"include_sources": ["chunks"]` searches documents only. One
`ACCESS` entry per owner lists the chunk and document ids returned, never their text.

**Without a `query`** it's a listing rather than a search: filters only, ordered by
`order_by` (`created_at`, newest first, or `due_at`, soonest due first, from metadata
`due_at` or `due_date`). There's no score breakdown and `ranked` is false. Listings are
audited too, but don't count as recent use.

**`POST /memories/batch-search`** takes up to 20 named searches or listings
(`{"queries": [{"name": "open_issues", "user_id": "...", "kinds": ["issue"]}, ...]}`)
and returns `{"results": {name: ...}}` in one round trip, embedding every query text
in a single call. Measured in-process on a MacBook Air with a 2,000-memory history:

| What | p50 | p95 |
| --- | --- | --- |
| One ranked search | 11.4 ms | 14.0 ms |
| Embedding one query (bge-small, CPU) | 4.1 ms | 4.2 ms |
| Batch of 4 listings + 1 query | 18.1 ms | 19.6 ms |

Each search writes one hash-chained `ACCESS` entry per user it returned memories for
(migration 0034; before, one per memory), appended as one batch.

**Index tuning** (migration 0017): the HNSW index on memory embeddings was dropped,
since exact per-scope ranking never used it but every insert maintained it; `memories`
gets fillfactor 85 so search's touch updates can stay HOT; scopes naming only a session,
and the expiry job, got indexes. `uv run python -m evaluation.db_latency` (free, no LLM)
times these paths on a throwaway database: one user with 20,000 memories over 20
sessions, 20 other users with 1,000 each, random vectors, and 8 to 13 random words per
text and query (so its searches are slower than the numbers above). p50 on a MacBook
Air, two runs each:

| What | Before (0016) | After (0017) |
| --- | --- | --- |
| Bulk load, per memory | 2.05 / 2.06 ms | 0.29 / 0.28 ms |
| Insert one memory | 3.78 / 3.78 ms | 1.03 / 1.80 ms |
| Search, 20,000-memory user | 166 / 168 ms | 153 / 155 ms |
| Search by session only | 139 / 143 ms | 106 / 106 ms |
| Expiry job scan | 10.1 / 10.4 ms | 0.91 / 0.93 ms |
| explain's latest-ranking lookup (5,000 ACCESS rows) | 0.15 / 0.16 ms | 0.16 / 0.16 ms |

The last row is why `audit_log` got no new index: the existing one is already enough.
Fillfactor applies to pages written after the migration; existing tables keep their
layout until rewritten (`VACUUM FULL memories`, which locks the table).

A search's `ACCESS` entry lists every memory it returned to that user, each with its
rank and score breakdown (`payload.memories`; never the query text). `explain` reads
back the latest entry listing the memory with a score (a GIN index finds it), so it
reports the numbers that were actually used, not a recomputation. Entries written
before migration 0034, one per memory, are read the same way.

## Profiles, reflection and temporary facts

- **Profile card.** `POST /scopes/{user_id}/profile/refresh` has the LLM write a few
  lines about the user from their current memories; every line cites the memory ids it
  rests on, and lines citing memories it wasn't shown are dropped. `GET .../profile`
  is one row read; a line whose memories were since replaced, reverted or forgotten
  comes back `stale: true`. Forget deletes it. Each refresh is a `PROFILE` audit entry.
- **Reflection.** `POST /scopes/{user_id}/reflect`, or as a job:
  `uv run python -m memory_layer.reflect --all --since 1d`. The LLM proposes observations
  that follow from several memories together ("tends to call in the evening"). Each
  must cite at least two current memories; they are stored as kind `observation`, trust
  `derived`, confidence capped at 0.8, with one provenance row per cited memory, and go
  through the same policy and reconciliation as any fact. Observations are never used
  as input to reflection.
- **Temporary facts.** With `MEMORY_LAYER_EXTRACT_VERSION=extract-v8`, extraction can mark
  a fact as true only until a date ("in Goa till Sunday"); it then lapses (its validity
  window closes) instead of being erased, so `as_of` still finds it. Opt-in until v8 is
  measured on LoCoMo; `extract-v5` is the default. (`extract-v7` is the same with the
  old Hindi and Hinglish rule, kept for reproducing earlier runs.)

## Entity graph

Optional, in Neo4j Community Edition. Turn it on with:

```bash
docker compose --profile graph up -d neo4j   # capped at 512 MB of heap for laptops
# in .env: MEMORY_LAYER_GRAPH_ENABLED=true (and MEMORY_LAYER_NEO4J_* if not the defaults)
uv run python -m memory_layer.graph_rebuild   # once, to index existing memories
```

- Each current memory is a `:Memory` node that `MENTIONS` its `:Entity` nodes
  (people, places, things, as extracted). Entities mentioned together get a weighted
  `CO_OCCURS` edge. Entities are kept per user, so two users' "Pune" never connect.
- **The bonus is weighted by rarity.** Sharing an entity that appears in nearly every
  memory (usually the user's own name) is worth almost nothing; sharing a rare one
  ("clothing store", "Rome") is worth close to 1. Precisely: the bonus is the inverse
  document frequency of the rarest shared entity, scaled to 0..1, and half of that
  for an entity that only co-occurs with one of the top matches' entities.
- **Measured: no recall gain on LoCoMo** (`conv-30`: 50.6% with the graph, 53.1%
  without; see [Evaluation](evaluation.md#evaluation)). It's off by default and adds ~25 ms per
  search. What it gives today is structure: the entities each memory is about, per
  user, which is also what `forget` purges.
- **Entities come from extraction.** `extract-v4` asks for the places, objects,
  activities and events a fact is about, not just the people. On two `conv-30`
  sessions that took one session from 2 distinct entities to 22. Near-synonyms
  ("dance team", "dance crew") still stay separate entities.
- **Postgres stays the source of truth.** The graph holds only current memories, and
  `graph_rebuild` regenerates it from Postgres at any time. Graphs built before the
  rarity weighting need one rebuild.
- **If Neo4j is down, add and search keep working**, without updating or using the
  graph (each call gives up after about 3 s, then Neo4j is skipped for 30 s).
  Run `graph_rebuild` afterwards to catch up.
- **Forget is the exception.** Entity names are personal data, so forgetting a user
  deletes their nodes too, inside the same transaction. If Neo4j can't be reached,
  nothing is forgotten and the API returns 503, rather than issuing a receipt for an
  incomplete erasure. Receipts say whether a graph was purged (`graph_purged`).
- Everything carries a namespace (`MEMORY_LAYER_GRAPH_NAMESPACE`), so several
  deployments or evaluation runs can share one Neo4j.
- Neo4j Community Edition is GPLv3. Running it as a separate service, as here, is
  fine; bundling it into something you distribute has licence implications.

## Bringing your own extraction

`POST /memories/add` also takes `facts` instead of `messages`, for applications that
extract facts themselves (with their own model, rules or form fields):

```json
{"user_id": "acme:42", "session_id": "chat_42", "facts": [{
  "text": "User's postcode is 10115.", "kind": "profile",
  "metadata": {"field": "postcode"}, "status": "unconfirmed", "confidence": 0.9,
  "source_message_id": "chat_42:t3", "source_excerpt": "my postcode is 10115",
  "extra": {"extractor": "form-parser-2"},
  "expires_at": null
}]}
```

- They skip extraction but **are still compared with existing memories**, so
  duplicates, refinements and contradictions are handled here as usual.
- `"reconcile": false` on a fact skips that comparison: it's stored as NEW, and later
  facts aren't compared with it either. Use it for records that must stand on their
  own, such as a summary of each call. Otherwise a summary that mostly repeats one of
  the call's facts is judged a duplicate of it and not stored, and one call's summary
  could replace another's. The write policy still screens it, and its `ADD` entry
  records `"reconcile": false`.
- `"on_contradiction": "replace"` lets the newer fact win a contradiction outright:
  the old memory is superseded (and kept in history) even when the two confidences
  are close, which would otherwise mark both `conflicted`. Use it for facts the
  person stated plainly ("I've moved; my new address is …"). An unconfirmed fact is
  still only held until confirmed. The `ADD` entry records it.
- `kind` is free text (up to 40 characters) and `metadata` is any JSON object. Kinds
  `commitment`, `complaint` and `issue` start with an open/closed state. A new
  version labelled plain `fact` keeps its predecessor's kind, so a refined
  commitment is still a commitment.
- `status: "unconfirmed"` stores it unconfirmed (see
  [Unconfirmed facts](#unconfirmed-facts)).
- `extra` is kept with that source's provenance and shown by `explain`.
  Provenance records the extractor as `client`.
- `expires_at`: after it, the memory drops out of search, prefetch and comparison.
- Forgetting a user also clears `metadata` and provenance `extra`.
- `PATCH /memories/{id}` with `{"metadata": {...}, "expires_at": ...}` merges
  metadata (a key set to `null` is removed) and sets or clears expiry. The audit entry
  lists the changed key names, not their values.
- The API turns memories past `expires_at` into tombstones like forget does, with one
  `EXPIRE` entry each, every `MEMORY_LAYER_EXPIRE_EVERY_MINUTES` (15). Until then,
  search already hides them. Retention settings can also expire idle memories,
  session memories and old turns ([Expiry and retention](operations.md#expiry-and-retention)).

New facts are compared with everything known about the user (or agent), not only the
current session: a new address on call 2 replaces the one from call 1. `session_id`
is still stored on each memory.

## Conversation start: prefetch

When a conversation starts there's no question to search with yet, and the person is
waiting. `GET /scopes/{user_id}/prefetch` returns, in one round trip:

- `open_commitments`: soonest due first, with `owed_by` and `due_date`;
- `open_complaints`: newest first;
- `to_confirm`: unconfirmed facts, worth checking with the person;
- `recent_facts`: the 10 newest;
- `took_ms`: time spent in the database.

It runs no LLM and no embedding: it's one SQL query on an index. It writes a single
audit entry listing the memory ids shown (no text). It deliberately doesn't count as
"recently used", or memories shown at every start would keep looking recent.

Measured over HTTP on a MacBook Air (API and Postgres on the same machine, one
request at a time) with `uv run python -m evaluation.prefetch_latency`:

| User's history | End to end p50 | p95 |
| --- | --- | --- |
| 2,000 memories | 4.5 ms | 6.0 ms |
| 20,000 memories | 14.6 ms | 16.0 ms |

A real deployment adds the network hop between the agent's server and the API, and
contention under concurrent requests, neither of which this measures.

## Unconfirmed facts

A fact is stored as **`unconfirmed`** when it comes from an untrusted source (a
document or tool output, see the write policy) or when you send it with
`"status": "unconfirmed"` in `facts` mode, e.g. because your own extractor wasn't sure.

- **Unconfirmed facts never override what's believed.** If one would refine or
  contradict an existing memory, it is stored linked to that memory, and the memory is
  left alone: the change is held.
- **Confirming:** the person saying it again (it's recognised as a duplicate of the
  held fact, from a trusted source) confirms it automatically, or the agent calls
  `POST /memories/{id}/confirm` after asking "did you mean Andheri?". Confirming
  applies any held change: the older memory is superseded, with no conflict margin,
  since the person just confirmed it.
- **Settling a conflict:** confirming either memory of a `conflicted` pair makes it
  the current one. Confirming the newer side supersedes the older one, which stopped
  being believed when the contradiction arrived. Confirming the older side means the
  newer fact was wrong: it is rejected (a `REJECT` entry says the conflict was
  settled), so `as_of` leaves it out, and the older one is believed again without a
  gap. If a later fact already replaced the current side, confirm answers 409.
- Confirm takes an optional `{"source_message_id", "source_excerpt", "actor"}`: the
  message where the person confirmed it is added to provenance (relation `CONFIRMS`),
  and the audit entry is a `CONFIRM`.
- **Rejecting:** `POST /memories/{id}/reject` when the person says it's wrong. The
  fact is kept for history with status `rejected`, and nothing it was holding happens.
- **Search includes unconfirmed facts by default**, flagged by their `status`, so an
  agent can ask about them; `"include_unconfirmed": false` leaves them out. They
  aren't in the entity graph until confirmed.

## Dates in past conversations

Extraction turns relative times into dates ("yesterday", "call me back tomorrow",
"in Goa till Sunday") from each message's `timestamp`. A message without one is dated
like its nearest neighbour that has one, and a conversation with none is dated with
the add's `observed_at`, or the server's current time (in its own time zone) if that
isn't given. The date given to the model includes the weekday, since models miscount
it. Live chat needs nothing if the server's time zone is the person's; otherwise send
timestamps with an offset. **When importing past conversations, send `observed_at`**
(or timestamps):

```json
{"user_id": "acme:42", "observed_at": "2023-05-08T13:56:00+05:30",
 "messages": [{"role": "user", "content": "I got back from Goa yesterday."}]}
```

gives "User returned from Goa on 7 May 2023.", not a date in the year the import ran.
The time zone matters for "yesterday" near midnight, so include it. Stored messages
keep what you sent: `observed_at` only dates them for extraction.

**A memory's validity follows when it was said**, not when it was stored:

- `valid_from` is the time of the message the fact came from: its timestamp, a
  neighbour's, or `observed_at`. Live chat without dates keeps the time it was written.
  `created_at` is always when memory_layer recorded it.
- When a newer fact replaces an older one, the older one's validity ends when the newer
  one was said, so `valid_at` in between finds the older one.
- **Older mail imported later doesn't override newer facts.** A refinement or an update
  said before the memory it would replace is stored as history: `superseded`, valid
  from when it was said until the newer memory began, with an `ADD` audit entry marked
  `historical`. A plain disagreement (two different birthdays) is still a conflict.
- The same fact from an earlier source moves its start back.
- Recency ranking counts from when a memory was last used, else from when it was said,
  so an imported old email isn't "recent".

Timestamps are free text, so only common forms are read: ISO 8601, email dates, and
written dates such as "8 May 2023" or "1:56 pm on 8 May, 2023". Anything else counts as
undated.

## Commitments and complaints

Besides plain facts, extraction (`extract-v5`) labels two kinds of memory a support
agent needs to carry from one conversation to the next:

| Kind | Example | Extra fields |
| --- | --- | --- |
| `commitment` | "Agent promised to call the user back on 9 May 2023." | `owed_by` (`user`, `agent` or a name), `due_date` |
| `complaint` | "User's order 4417 arrived with a cracked door." | none |

Both start `open`. `POST /memories/{id}/close` marks a commitment done or a complaint
resolved, with an optional note. The audit log records that it was closed, but not
the note. Search can narrow to them: `"kinds": ["complaint"]` or
`"open_items_only": true`. MCP search results include `kind`, `item_state` and
`due_date` for these.

Forgetting a user also erases `owed_by` and closing notes, since both can name
people; a database constraint enforces it. Due dates are worked out from message
timestamps ("tomorrow" said on 8 May becomes 9 May), so pass timestamps when you
have them.

## Background jobs

A document can take minutes to read, embed and learn from, and an import one LLM call
per fact; behind a proxy with a 60 s timeout the client would give up and send it
again. `POST /documents?wait=false` and `POST /imports?wait=false` answer `202` at once
with a job (`{"id", "kind", "status": "queued", ...}`), and `GET /jobs/{id}` reports
`queued`, `running`, `done` with the result the request would have returned, `failed`
with the error, or `cancelled`. Without `wait=false` both work as before. Hook saves
always go through a job, so a restart doesn't lose them.

A job is stored with what it needs (the request; a file's bytes) and started straight
after the answer. A thread in the API (`MEMORY_LAYER_JOB_WORKER`, on by default, or
`python -m memory_layer.worker` on its own) picks up a job left waiting: one queued just
before a restart, or one whose process died mid-way (after 15 minutes). A job that
fails at the LLM is tried again, up to 3 times; anything else fails it. The request and
the file are cleared when the job ends. Forgetting a user cancels their queued jobs and
clears every job's copy of what they sent; a job already running stops writing for them
(see [Forgetting](#forgetting)) and ends `cancelled`.

## Documents

`POST /documents` takes text an application wants memory_layer to read: JSON
`{"user_id": "asha", "text": "...", "title": "...", "external_id": "kb:refunds"}`, or a
multipart form with a `file` (plain text, Markdown, HTML, PDF or DOCX) and the same
fields. Anything else is refused with 415; a file over `MEMORY_LAYER_DOCUMENT_MAX_BYTES`,
or text over `MEMORY_LAYER_DOCUMENT_MAX_CHARS`, with 413. So is a small file that would
unpack into far more work: a DOCX whose parts unpack to over
`MEMORY_LAYER_DOCUMENT_MAX_UNPACKED_BYTES` (50 MB; checked before it is parsed), or a PDF
that takes over `MEMORY_LAYER_DOCUMENT_MAX_EXTRACT_SECONDS` (60) to read. PDF text is
counted page by page, so an oversized PDF stops at the page that crosses the limit.

1. **Text.** HTML loses scripts, styles and navigation; HTML and DOCX headings become
   Markdown `#` lines; PDFs are read page by page (at most
   `MEMORY_LAYER_DOCUMENT_MAX_PDF_PAGES`). Each version records which extractor read it.
2. **One canonical form.** Unicode NFC, `\n` line endings, no trailing spaces, at most one
   blank line in a row; its sha256 is the version's content hash.
3. **Screened** like conversation turns: card, Aadhaar and PAN numbers are cut out before
   anything is stored. With `MEMORY_LAYER_SENSITIVE_DATA__HEALTH=block`, a document that
   mentions health details is refused (422): there is no single value to cut out.
4. **Versioned.** With an `external_id`, sending it again makes a new version when the
   content changed (also when it went back to an earlier text) and changes nothing
   when it didn't. Without one, the same text in the same scope is recognised by its
   hash. The old version's chunks are marked superseded, with the time they stopped
   being current.
5. **Chunked** by section (a heading starts one) and paragraph, about
   `MEMORY_LAYER_CHUNK_TARGET_TOKENS` each with `MEMORY_LAYER_CHUNK_OVERLAP_TOKENS` of overlap.
   Tokens are approximate, about 4 characters each. Every chunk is an exact slice of
   the version's text, so its offsets point at what it says.
6. **Write policy per chunk.** Documents are `external` (an admin key may send
   `"trust": "user"` for a person's own notes), so a chunk that reads like an
   instruction to the agent is quarantined, as a fact from a tool result would be.
7. **Embedded** with the title and its heading in front of the text (the text alone is
   stored), outside any transaction.

The version, its chunks and one `DOC_ADD` or `DOC_VERSION` entry are written in one
transaction. The entry holds ids and counts only: no title, text or hash.
`GET /documents/{id}` lists versions and chunk offsets, never chunk text. Search returns
chunks with `chunks_k` ([above](#how-search-ranks)).

**Learning facts.** With `extract_facts` (the default; it needs an LLM configured, 503
without one, so send `false` to only store and index), the LLM reads the version's
active chunks with its own prompt, `extract-doc-v1`: facts the document states, each
standing alone with its subject named, each citing the chunk it came from. Chunks go
`MEMORY_LAYER_DOCUMENT_EXTRACT_CHUNKS_PER_CALL` (4) per call, labelled `c1`, `c2`, ... and
mapped back to their ids. Quarantined chunks are never sent: their text could steer
the extraction. Each fact then takes the normal write path with its chunk as the
source: screened for sensitive values, checked by the write policy against that chunk,
held `unconfirmed` as external content (`MEMORY_LAYER_EXTERNAL_FACT_STATUS`), and compared
with what is already known, so a fact the next version repeats is recognised and gains
provenance for the new chunk. No conversation turns are kept for documents.

Each memory's provenance names the chunk (`source_message_id` `chunk:<id>`), and
`GET /memories/{id}/explain` shows each such source's document, version, title and
offsets next to the excerpt. The write path's audit entries for these facts carry
`document_id` and `version_id`, so `GET /documents/{id}` lists everything a document
taught. Search hits themselves are unchanged.

A document costs one extraction call per 4 chunks plus one comparison call per fact
that resembles something stored. At most `MEMORY_LAYER_DOCUMENT_MAX_EXTRACT_CHUNKS` (200)
chunks are read per request; the response's `chunks_pending` counts what is left, and
sending the same document again (nothing is re-stored) reads the rest. The same goes
after an LLM failure: chunks are marked read only once their facts are written. A
request claims the chunks it reads first, so two sends of one document at the same
time (a client retrying after a proxy timeout, a connector run twice) never pay to read
the same chunk twice; a claim whose request died is free again after 15 minutes, and
chunks a failed request didn't read are freed at once.

A document an admin key sent with `"trust": "user"` (a person's own notes) teaches facts
as the person would: they apply at once instead of being held.

**When a document changes.** Once a new version has been read in full (at once when
`extract_facts` is false: nothing will be re-read), memory_layer looks for memories whose
only live source is an earlier version of it: no chunk of the new version, of another
document, no conversation, no person's confirmation. By default
(`MEMORY_LAYER_DOCUMENT_CHANGED_FACTS=flag`) they stay believed and gain
`source_changed_at`, with an `UPDATE` audit entry each; the ingest response counts them
in `facts_flagged`. `POST /memories/{id}/confirm` clears the flag, `/reject` rejects the
memory, and a later version that states it again clears it too. With `revert`, they are
reverted instead (`facts_reverted`) and the versions they replaced come back. Facts the
new version repeats were recognised while it was read and gained it as a source, so
they are untouched. `source_changed_at` appears on a memory only when it is set: every
other memory, and every response before documents existed, looks the same as before.

**Deleting and reverting.** `DELETE /documents/{id}` with a `reason` (and optionally
`"dry_run": true`) deletes a document: its chunks stop being returned (with `as_of`
before the delete they still are), facts it alone taught are reverted and the versions
they replaced come back, and facts with other sources stay without it. It returns a
receipt (`chunks_removed`, `memories_reverted`, `memories_restored`, `memories_kept`,
`audit_seq`, `chain_head`) and writes per-memory `REVERT`/`RESTORE` entries closed by
one `DOC_DELETE`. For a poisoned document use `POST /scopes/{user_id}/revert` with
`"document_ids": [...]`: the same undoing under one `DOC_REVERT`, but its chunks are
marked reverted and never returned again, not even with `as_of`. Both keep the
document's text (erasing it is what forget does); sending the same document again
brings it back as a new version.

## Forgetting

`POST /scopes/{user_id}/forget` with a `reason` (kept forever in the audit log, so use a
ticket number, not personal details):

- Every memory of the user becomes a **tombstone**: status `forgotten`, and the text,
  entities and embedding are erased. The id, scope, timestamps and version links stay,
  so history still shows that something existed and when it was forgotten.
- Provenance keeps which message each memory came from but loses the quoted excerpt
  and the classifier's reason.
- The user's stored conversation turns lose their text, embedding, role (which can
  be a speaker's name) and when they were said, keeping only their ids; the receipt
  counts them in `turns_forgotten`.
- **A request already writing for the user when the forget comes stops there.** Forget
  takes the per-user lock every write takes, and each write checks, under it, that no
  forget of the user was logged since its request began writing. So what an add (or a
  document ingest, an import, a hook save) had written before the forget is erased with
  the rest, and nothing it would have written after is: those facts come back under
  `failed` ("this user was forgotten while the request ran"), and a document not yet
  stored is refused with 409. A request that starts after the forget writes normally,
  since user ids get reused.
- Database constraints refuse a "forgotten" row (memory, turn or connector) that still
  holds any of it.
- The user's documents become tombstones too, with every version and chunk: a
  forgotten document keeps no title, external id or metadata, a version no text or
  content hash (a hash of someone's text is a fingerprint), a chunk no text, heading or
  embedding. Database constraints refuse anything less. The receipt counts them in
  `documents_forgotten` and `chunks_forgotten`. Their connectors are disconnected
  (`connectors_disconnected`), and every one of the user's connectors, those stopped
  earlier included, is renamed "forgotten" and loses its last sync report. To erase only what one connector taught, disconnect it
  with `forget` ([Connectors](integrations.md#connectors)).
- The audit log is not edited. It never held content in the first place, only ids
  and numbers. Forgetting appends one `FORGET` entry per memory, then a summary, as
  one batch: 0.06 s for a user with 2,000 memories, 0.58 s for 20,000 (it was about
  11 s when entries were written one at a time). Expiry is the same.

The response is a **receipt**:

```json
{
  "receipt_id": "…", "user_id": "asha", "memories_forgotten": 3, "turns_forgotten": 12,
  "documents_forgotten": 1, "chunks_forgotten": 8,
  "reason": "ticket 42",
  "forgotten_at": "…", "audit_seq": 57, "chain_head": "9f2c…"
}
```

Keep it somewhere other than this database. Later,
`GET /audit/verify?anchor_seq=57&anchor_hash=9f2c…` proves the log still contains that
exact entry.

### Forgetting one memory

`POST /memories/{id}/forget` with a `reason` forgets one memory instead of the whole
user: "forget my diagnosis", or a corrected fact's old wording. It needs a key with
`erase` access.

- The memory and every version of it become tombstones, as a user's forget leaves
  them. With `"versions": "this"`, only this version goes, for example the old wording
  of a fact since corrected, and the current one stays.
- Observations reflection drew from any of them go too, since they can restate it.
- The messages they were learned from are erased whole (`"sources": false` keeps
  them). Anything else said in those messages goes with them; facts learned from them
  stay.
- The user's profile card is deleted, since it may summarise the fact. The next
  refresh rebuilds it.

The receipt (`"kind": "memory"`) lists the memory ids and message ids. Its own audit
action, `MEMORY_FORGET`, keeps the restore replay from ever treating it as a whole
user's forget, and the replay re-applies it after a restore like any other receipt.

### Forgetting a session's anonymous rows

A conversation can be stored before anyone knows who the person is: an anonymous chat,
or a call before the caller was identified. Its memories, turns and documents carry a
session id and no user id, so no user's forget reaches them.
`POST /sessions/{session_id}/forget` with a `reason` forgets them: memories and
documents become tombstones, turns are erased, the session's connectors are
disconnected and renamed, as a user's forget leaves them. `agent_id` narrows it to one
agent's rows. Rows of the session that have a user id stay: they go with that user's
forget.

It needs an admin key (agent keys are limited to user ids, and these rows have none),
and returns a receipt (`"kind": "session"`) the restore replay re-applies. Forget a
session once it has ended: a write still running for it can store after.

### Exporting what is stored about a user

For an access or portability request, `GET /scopes/{user_id}/export?reason=...` (admin
keys only) streams everything the database holds about the user as JSON Lines: a
header, one line per row (`{"type": "memory", "row": {...}}`) of every memory version
and status, provenance, turns, documents with their versions and chunks, profiles,
import and connector records, and the audit entries about the user, then an `end` line
with a count per kind. A stream without the `end` line was cut short. Text is as stored,
so what screening redacted stays redacted; embeddings and forgotten rows are left out.
Tables are read in pages on short-lived connections, so the export isn't a snapshot of
one instant. The request is audited (`EXPORT`, with the reason) before the first row is
sent. In Python: `for line in client.export("asha", reason="access request 7"): ...`.

## The audit log

Every change is appended to `audit_log` with
`hash = sha256(prev_hash + canonical_json(entry))`, starting from 64 zeros.
`GET /audit/verify` walks the chain and reports the first entry that doesn't match.

A full check reads every entry, and every search adds some, so it is bounded: only one
runs at a time in each API process (another gets 503 with `Retry-After` if it can't
start within 30 seconds), and for `MEMORY_LAYER_AUDIT_VERIFY_REUSE_SECONDS` (300) after
one passes, the next is answered from it plus a check of everything added since. The
report then says when that full check ran (`full_check_at`) and where it ended
(`since_seq`). A receipt inside that part is still checked on its own: its entry is
recomputed from its contents and must link to the entry before it, so an edit to the
receipt's entry shows at once. The log refuses changes (migration 0001), so only the
database owner could alter an entry, and a change to any other entry in those minutes
would show at the next full check. Set it to `0`
to read everything every time. A check since an earlier head is never held back.

| Tampering | Caught? |
| --- | --- |
| Edited row | Yes, at that entry: its hash no longer matches its contents |
| Edited and re-hashed row | Yes, at the next entry: its `prev_hash` no longer matches |
| Deleted row in the middle | Yes, as a gap in `seq` |
| Deleted newest rows | Only when verifying against a receipt (or any saved `seq`/`hash`) from before the deletion |
| Whole chain recomputed from some point on | Only against a receipt from after that point |

Actions are memory_layer's own (`ADD`, `UPDATE`, `SUPERSEDE`, `CONFLICT`, `ACCESS`,
`FORGET`, `CONFIRM`, `REJECT`, `EXPIRE`, `QUARANTINE`, `REVERT`, `RESTORE`, `PROFILE`,
`REFLECT`, `SCREEN`, `IMPORT`, `KEY_CREATE`, `KEY_REVOKE`, and for documents and
connectors `DOC_ADD`, `DOC_VERSION`, `DOC_DELETE`, `DOC_REVERT`, `CONNECTOR_CREATE`,
`CONNECTOR_UPDATE`, `CONNECTOR_DISCONNECT`, `SYNC_RUN`; see `AuditAction` in
`audit/chain.py`) or an application's, prefixed `APP_`
(`POST /audit/events`), so an app event can never pass for one of memory_layer's.
Entries carry the `user_id` they concern, which is part of the hashed data when set;
entries written before that column existed still verify unchanged.
`GET /audit/entries?user_id=...&action=APP_CONSENT` lists a user's entries. App event
payloads are capped at 8 KB and, like every payload, must hold ids and counts, never
what someone said: the log outlives a forget.

A trigger also rejects `UPDATE`, `DELETE` and `TRUNCATE` on the table. That stops
mistakes, not a determined table owner: the hash chain plus hashes kept elsewhere are
the real check.

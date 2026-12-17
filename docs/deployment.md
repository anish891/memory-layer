# Limitations and deployment

Part of the [memory_layer docs](../README.md#documentation).

## Limitations

- **Access control is per key: a user-id prefix and a level, nothing finer.** A key
  reads, writes, or also erases ([API keys](api.md#api-keys)); new agent keys write but
  can't forget unless made to. There is no per-user or per-route grant beyond that, and
  no rotation beyond making a new key and revoking the old (keys can expire). Rate limits are per key and per
  process (see [API keys](api.md#api-keys)). Failed logins are limited per client
  address (`MEMORY_LAYER_AUTH_FAILURES_PER_MINUTE`); behind a proxy that takes
  `FORWARDED_ALLOW_IPS` ([Running it in production](operations.md#running-it-in-production)).
  Run it behind TLS: keys travel in a header.
- **Recall depends on turns.** Memories alone scored below raw-turn retrieval on both
  held-out conversations (54% against 65%, 47% against 56%): extraction drops detail
  that questions later ask about. With `turns_k` the answer comes from both, which
  needs the turns kept (the default) and doubles the prompt. Memories alone were
  measured on those two conversations only; the full run on all ten measured the setup
  with turns (69.6% with the older prompts and 66.4% with the v0.8.0 defaults, against
  52.4% for raw-turn retrieval). Every LoCoMo number is with Claude Haiku 4.5 on
  Bedrock; the default free OpenRouter model hasn't been measured.
- **The graph doesn't improve recall** (measured on one held-out conversation). It
  links memories by shared entities only, with no typed relations, and at its default
  weight (0.05) it can only reorder near-ties. Dropping memories doesn't lower `CO_OCCURS`
  weights (`graph_rebuild` resets them).
- **The LLM sees everything users say.** Privacy is only as good as the LLM provider.
  Free hosted models may log prompts; for real user data, use a self-hosted model or a
  provider with a no-retention agreement.
- **Forgetting stops at this database.** It doesn't reach backups, LLM provider logs,
  or copies your agent made of what it was told.
- **Validity is when a fact was said, not when the event happened.** "I moved to Pune
  in 2019", said in 2023, is valid from 2023; the 2019 survives only in the text. Message
  timestamps in unusual formats aren't read, and such messages count as undated.
- **The classifier runs on almost every fact.** Once a scope has any memory, each new
  fact costs a second LLM call, related or not. A similarity cutoff doesn't help with
  bge-small: over about 2,700 classifier decisions in the LoCoMo runs, facts it linked
  as refinements or contradictions were as little as 0.63 similar, while facts it
  called NEW usually had a closest match around 0.8. The highest cutoff that misses
  no link (0.6) would skip about 1% of calls.
- **Search is tuned for English.** The default embedding model (bge-small-en) is
  English-only, so memories and queries in other languages match poorly.
- **Confirming late doesn't re-check.** If the memory a held change would replace is
  replaced by something else first, confirming the held fact makes it active without
  comparing it with that replacement, so two current memories can disagree.
- **Races.** New facts for one user are written one at a time, each looking again
  for similar memories first; but a fact whose comparison raced three times is stored
  as new without that second look, so a duplicate is still possible there. A write
  that overlaps a forget can't land after it: forget takes the same per-user lock, and
  a request that began before the forget drops what it hadn't written yet (reported
  under `failed`, or 409 for a document).
- **The audit log grows with every search** (one entry per search for each user it
  returned memories for, listing them) and is never pruned: the hash chain must stay
  whole from its first entry. Partitioning it by month waits for an archiving policy.
- **Every audit append takes one lock for the whole database.** That keeps the hash
  chain a single line, but it means every write and every search (which records what
  it returned) queue at that step, across all users. Fine for one team's agent; at
  high search volume it is the first bottleneck. Measure before scaling out.
- **The hash chain proves integrity, not truth.** It shows the log wasn't altered, not
  that the extracted facts are right. A database owner can rebuild the whole chain;
  only hashes kept elsewhere (receipts) catch that.

## How I'd deploy this for a customer

**Scope.** One agent, one use case, one team: for example a support assistant that
remembers customer preferences and open issues. Memories are scoped per end user. No
regulated data categories (health, payment) in the first phase.

**Rollout.**

1. **Shadow mode (2–4 weeks).** Run `add` on real conversations, but the agent doesn't
   read memories yet. Review a sample of extracted facts every week for accuracy and
   for things that shouldn't be stored, and tune the prompt and confidence threshold.
2. **Read-only recall.** The agent starts using `search`. Compare resolution time and
   customer satisfaction against conversations without memory.
3. **Full use.** Agents rely on memory; `explain` is wired into the support console,
   so a human can see why the agent said what it said.
4. **Forget workflow last but before go-live.** Wire `forget` to the customer's
   existing data-deletion process and store receipts in their ticketing system, and
   `export` to their access-request process.

**Data retention policy.**

| Data | Kept for |
| --- | --- |
| Active memories | Until forgotten or past their `expires_at`; with `MEMORY_LAYER_RETENTION_IDLE_DAYS=365`, also once no search has returned them for 12 months |
| Session-scoped memories | Same; with `MEMORY_LAYER_RETENTION_SESSION_DAYS=30`, also 30 days after they were made |
| Provenance excerpts | Same as the memory; erased on forget |
| Conversation turns | Until forgotten; with `MEMORY_LAYER_RETENTION_TURN_DAYS`, that long (or not kept: `MEMORY_LAYER_KEEP_TURNS=false`) |
| Documents (versions, chunks) | Until forgotten or past their `expires_at` |
| Audit log | 7 years, or the customer's legal requirement; holds ids, numbers, actors and free-text reasons, including each forgotten user's id (so use pseudonymous user ids) |
| Forget receipts | Stored by the customer, outside this database, for as long as the audit log |
| Backups | 30 days, so a forget is complete everywhere within 30 days; say so in the privacy notice. A restore brings back users forgotten since the backup: [forget them again](operations.md#restoring) from the receipts |

The API applies these every `MEMORY_LAYER_EXPIRE_EVERY_MINUTES` (15): what's due becomes
a tombstone, as forget leaves it, with an `EXPIRE` audit entry saying why. The three
retention settings are off until set; pick the periods for the privacy notice, and set
them before go-live. See [Expiry and retention](operations.md#expiry-and-retention).

**Before go-live.**

- Run it with `docker-compose.prod.yml` (or the same settings elsewhere):
  `MEMORY_LAYER_ENVIRONMENT=production`, so the server refuses to start on the development
  passwords in `docker-compose.yml` and `.env.example`, or with auth turned off; a real
  database password; restarts; nothing published but the API, on loopback, behind a TLS
  proxy whose address the API trusts for client addresses. See
  [Running it in production](operations.md#running-it-in-production).
- One agent key per customer application, scoped to its user-id prefix, with TLS in
  front: `write` for the agent, `read` for dashboards, and `erase` only for the one
  process that handles deletion requests. Give keys an expiry (`--expires-in`) and
  rotate them before it.
- An LLM with a data-processing agreement, or self-hosted. Production refuses a free
  (`:free`) OpenRouter model unless `MEMORY_LAYER_ALLOW_FREE_MODELS=true`, and asks
  OpenRouter for providers that don't keep prompts
  (`MEMORY_LAYER_OPENROUTER_DATA_COLLECTION`, `deny` by default in production).
- Leave `MEMORY_LAYER_MCP_DESTRUCTIVE_TOOLS` off unless agents must forget or revert
  themselves: text an agent reads could talk it into calling those tools.
- A daily job that verifies the chain and publishes its head hash somewhere the
  database owner can't edit.
- Monitoring: scrape `/metrics` with an admin key (LLM calls by outcome and latency,
  facts not written, request latency and errors by route, audit-log length), and alert
  on readiness failures, LLM errors and 5xx rates. Ship the JSON logs
  (`MEMORY_LAYER_LOG_FORMAT=json`) to your log store; see
  [Logs and metrics](operations.md#logs-and-metrics).

**Risks.**

| Risk | Mitigation |
| --- | --- |
| Wrong memories (hallucinated or misattributed facts) | Shadow mode; confidence threshold; facts must cite a real message; `explain` for review |
| Memory poisoning: a user plants instructions that later reach the agent | Write policy quarantines instruction-like facts, and only admin keys can read or release them; external facts held unconfirmed; bulk revert by source; and treat memories as untrusted data in the agent prompt, never as instructions |
| Personal data sent to a third-party LLM | DPA or self-hosted model; don't store regulated categories |
| A forget that doesn't reach every copy | Documented backup window; receipts and a [forget ledger](operations.md#the-forget-ledger), replayed after any restore |
| Cost: two LLM calls per fact at write time | Batch per conversation, not per message; measure in shadow mode |

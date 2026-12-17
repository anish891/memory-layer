# Running it: production setup, backups, restore, upgrades and rollback

Part of the [memory_layer docs](../README.md#documentation).

## Running it in production

`docker-compose.yml` is for development: its database password is published in this
repository, and nothing restarts. For a server, add `docker-compose.prod.yml` on top:

```bash
# .env next to the compose files: POSTGRES_PASSWORD, the LLM key, and the rest of
# .env.example that applies.
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build --wait
```

It requires `POSTGRES_PASSWORD` (compose refuses to start without one), turns on
production mode (the server then refuses development passwords, auth turned off and
free LLM models), restarts every service after a crash or reboot, publishes neither
database, and publishes the API on this host's loopback only (`API_PORT`, 8000).

**Put a TLS proxy in front** on the same host (Caddy, nginx, a cloud load balancer's
agent), forwarding to `http://127.0.0.1:8000`. Keys travel in a header, so never serve
the API without TLS. With Caddy that is one line in a Caddyfile:
`memory.example.com { reverse_proxy 127.0.0.1:8000 }`.

**Client addresses.** The per-address limits (bad keys; all requests when auth is off)
and the access log need the real client's address. A proxy says it in
`X-Forwarded-For`, and the API believes it from the addresses in `FORWARDED_ALLOW_IPS`.
A proxy on this host reaches the container through Docker's gateway (`172.17.0.1` or
similar, not `127.0.0.1`), so the override sets `FORWARDED_ALLOW_IPS=*`: safe because
only this host can reach the loopback port. If you publish the API more widely, set it
to your proxy's address instead, or anyone could claim any address. Without it, every
client behind the proxy shares one address: after 30 bad-key requests from anyone, every
client with a wrong key gets 429 for the rest of the minute.

With several API containers, also set `MEMORY_LAYER_AUTO_MIGRATE=false` and migrate as
its own step (see [Upgrading](#upgrading)).

**CPU for the local models.** Every search and add embeds on the API's CPU (and
reranks, with a rerank model). Each model call uses `MEMORY_LAYER_MODEL_THREADS` threads
(2), and at most `MEMORY_LAYER_MODEL_CONCURRENCY` calls run at once (by default the cores
the process may use divided by the threads); the rest wait their turn rather than all
slowing down together. A container limited by a CPU quota (`cpus:` in compose) still
sees all the host's cores, so set `MEMORY_LAYER_MODEL_CONCURRENCY` to the quota divided
by the threads, e.g. 2 for `cpus: 4`.

**Search throughput.** One API process served about 345 searches a second in a load
test (30 at once, 300 memories, one 10-core laptop; p50 78 ms, p95 140 ms), against
about 140 before 13 December 2026. Two costs are paid per call rather than per search:
embedding the query (a small model's forward pass is mostly Python overhead that holds
the GIL, so threads can't run two at once) and appending the search's audit entry (one
lock and one commit for the whole log). Searches that arrive while either is busy now
share the next call: their queries are embedded in one batch and their audit entries
appended in one transaction. Postgres was mostly idle throughout. More worker processes
(uvicorn reads `WEB_CONCURRENCY`) added little on top (350 to 375 with four), and each
runs its own job worker and keeps its own rate-limit counts, so one process is the
default.

**The container.** The API runs as an unprivileged user on a read-only root
filesystem, with no Linux capabilities and `no-new-privileges`; it writes only the
model cache volume and `/tmp` (a tmpfs). On `docker compose stop` requests in flight
get 20 seconds to finish (`--timeout-graceful-shutdown`) before the job worker stops;
compose waits 30 (`stop_grace_period`) before killing it.

**The models and the network.** The embedding model (and a rerank model, if set)
downloads from Hugging Face the first time, at a pinned revision, into the model cache
volume. After that it loads from the cache without contacting Hugging Face, so a host
with no internet access starts in seconds. With an empty cache and no network the
first search fails with "couldn't find them in the cached files": copy a cache filled
elsewhere into the volume (`/home/app/.cache/huggingface`).

## Background jobs

Documents and imports sent with `?wait=false`, and every hook save, run as jobs
(`jobs` table). Each starts right after its request; a thread in each API process
picks up any left waiting more than 30 s (a restart) or running more than 15 minutes
(a process that died). With several API containers every one of them polls, safely
(`FOR UPDATE SKIP LOCKED`); to run jobs elsewhere instead, set
`MEMORY_LAYER_JOB_WORKER=false` and run `python -m memory_layer.worker` as its own service.
A job's status is `GET /jobs/{id}`; failed jobs keep their error, not their input.

## Expiry and retention

Every `MEMORY_LAYER_EXPIRE_EVERY_MINUTES` (15; the first run a minute after start), the
API's background thread (or `python -m memory_layer.worker`) turns what's due into
tombstones, as forget leaves them:

| What | When | Setting |
| --- | --- | --- |
| Memories and documents | past their `expires_at` | always |
| Memories | no search has returned them in this many days (never returned: made that long ago) | `MEMORY_LAYER_RETENTION_IDLE_DAYS` |
| Memories in a session | this many days after they were made | `MEMORY_LAYER_RETENTION_SESSION_DAYS` |
| Kept conversation turns | this many days after they were kept | `MEMORY_LAYER_RETENTION_TURN_DAYS` |

The three retention settings are off until set. Each memory or document leaves an
`EXPIRE` audit entry whose reason says which rule took it; turns leave one per user,
with the count. Several API processes can run it at once: what one erased, another
skips. To run it now, or on your own schedule with `MEMORY_LAYER_EXPIRE_EVERY_MINUTES=0`:
`python -m memory_layer.expire`.

Setting a retention period erases everything already past it on the next run, and
that can't be undone. To see how much that is, run `python -m memory_layer.expire` with
the new settings against a [restored copy](#restoring) first: it prints how many
memories, documents and turns it erased there.

## Logs and metrics

**Logs** go to stderr (`docker compose logs api`), at `MEMORY_LAYER_LOG_LEVEL` (INFO).
`MEMORY_LAYER_LOG_FORMAT=json` (the production override sets it) writes one JSON object
per line for a log collector; `text` is for reading. Every line carries its request's
id, which the API also returns in the `X-Request-ID` header (a caller's own id is kept
if it looks like one), so a failure a client reports can be found. There is one access
line per request, naming the route as declared (`POST /scopes/{user_id}/forget 200
412ms`): user ids, which appear in paths, never reach the logs, since logs outlive a
forget. Health probes and `/metrics` are counted but not logged. Log lines that need to
refer to a user use a short hash (`u:3f2a9c...`).

**Metrics.** `GET /metrics` (admin key) serves this process's counters in Prometheus'
text format:

| Metric | What |
| --- | --- |
| `memory_layer_http_requests_total{method,route,status}` | Requests, by route as declared |
| `memory_layer_http_request_seconds` (sum, count) | Time spent answering them |
| `memory_layer_llm_calls_total{outcome}` | LLM calls: `ok`, `error`, `budget` (refused, the request's time was up) |
| `memory_layer_llm_call_seconds` (sum, count) | Time spent in LLM calls |
| `memory_layer_facts_failed_total` | Facts extracted but not written |
| `memory_layer_audit_log_entries` | Entries in the audit log (it grows with every search) |

Counters are per process and start at zero when it starts; with several processes,
scrape each. Worth alerting on: `/health/ready` failing, a rising share of LLM calls
that aren't `ok`, any `facts_failed`, 5xx responses, and 503s from
`/memories/add` (all LLM slots busy).

Everything memory_layer keeps is in Postgres. The entity graph (Neo4j) is rebuilt from
it (`python -m memory_layer.graph_rebuild`), and the embedding model downloads again on
first use, so neither needs a backup. Keep the API's settings (`.env`, keys to the LLM
provider) in your secret store, not in the backups.

The commands below use the `docker-compose.yml` names (service `postgres`, user and
database `memory_layer`); substitute your own for a managed database.

## Backups

- **Nightly logical dump**, kept outside the database host:

  ```bash
  docker compose exec -T postgres pg_dump -U memory_layer -d memory_layer -Fc \
    > "memory-layer-$(date +%F).dump"
  ```

  A managed Postgres (RDS, Cloud SQL, Supabase, ...) gives you snapshots and
  point-in-time recovery instead; turn them on, and still take a dump before each
  upgrade.
- **Encrypt them.** A backup holds everything users told the agent, as the database
  does.
- **Retention is part of your forget promise.** A forget doesn't reach backups. Keep
  them only as long as your privacy notice says forgetting can take (the
  [deployment guide](deployment.md#how-id-deploy-this-for-a-customer) suggests 30
  days), and delete older ones.

### The forget ledger

Restoring a backup brings back every user forgotten after it was taken. The only way
to forget them again is a record kept outside the database: the receipts. Keep the
receipts the API returns (in each erasure request's ticket), and also keep a ledger of
every forget, taken from the audit log on the same schedule as the backups and stored
apart from them:

```bash
# Run after each backup. --after-seq: the last ledger line's audit_seq (0 the first time).
docker compose exec -T api python -m memory_layer.reforget ledger --after-seq 0 \
  >> forget-ledger.jsonl
```

Each line is a forget receipt (JSON): a whole user's, one memory's (`"kind":
"memory"`, from `POST /memories/{id}/forget`), or a session's anonymous rows
(`"kind": "session"`, from `POST /sessions/{id}/forget`), and replay re-applies each
as what it was. The ledger holds user ids and reasons, so protect it like the backups. A forget made after the last ledger run exists only in its
receipt, until the next run, so keep both.

## Restoring

Practise this once a quarter on a scratch database, so the first real restore isn't
the first time.

1. **Stop the API** (`docker compose stop api`). Nothing may write until step 6: an
   entry written in between takes the place of the ones the restore lost.
2. **Restore** into an empty database:

   ```bash
   docker compose exec -T postgres dropdb -U memory_layer memory_layer
   docker compose exec -T postgres createdb -U memory_layer memory_layer
   docker compose exec -T postgres pg_restore -U memory_layer -d memory_layer \
     < memory-layer-2026-12-10.dump
   ```

3. **Migrate**, if the image is newer than the backup:
   `docker compose run --rm api python -m memory_layer.migrate`.
4. **Forget again whoever the backup brought back.** Put the ledger and any receipts
   issued since its last run in one file, look at the dry run, then run it and keep
   the new receipts:

   ```bash
   docker compose run --rm -T -v "$PWD:/restore" api \
     python -m memory_layer.reforget replay /restore/forget-ledger.jsonl --dry-run
   docker compose run --rm -T -v "$PWD:/restore" api \
     python -m memory_layer.reforget replay /restore/forget-ledger.jsonl > new-receipts.jsonl
   ```

   A receipt whose entry is in the restored audit log was taken before the backup and
   is left alone. Every other user is forgotten again, with a new receipt whose reason
   names the old one, so running it twice forgets nobody twice. The command then
   verifies the chain and prints its new head.
5. **Rebuild the graph**, if it is on: `python -m memory_layer.graph_rebuild`.
6. **Start the API**, and republish the chain head wherever you anchor it: the restore
   changed it, so heads published after the backup no longer match.

Everything written between the backup and the failure is lost (with point-in-time
recovery, only what came after the recovery point). Tell the users and applications
whose writes were lost.

## Upgrading

1. Read the release notes from your version to the new one.
2. **Take a backup** (above) and a ledger run, right before.
3. **Migrate once, then start the new version.** The image applies pending migrations
   when it starts, which is fine for one API container. With several, set
   `MEMORY_LAYER_AUTO_MIGRATE=false` on them and run the migration as its own step
   first, so they don't all try at once:

   ```bash
   docker compose run --rm api python -m memory_layer.migrate
   docker compose up -d api
   ```

   Until it has run, `/health/ready` answers 503 (`not migrated`), so a load balancer
   holds traffic back from containers of the new version.
4. Check `/health/ready`, and `GET /audit/verify`.

What the migrator does, so a failure is easy to read:

- **Each file is its own transaction.** If one fails, the files before it stay
  applied and the failing one rolled back; fix the cause and run it again.
- **It waits at most `MEMORY_LAYER_MIGRATION_LOCK_TIMEOUT_SECONDS` (10) for a table
  lock**, then fails (`lock timeout`), instead of queueing behind live traffic and
  holding up every request behind it. Run it again when traffic is quieter, or raise
  the timeout (`0` waits as long as it takes).
- **It refuses to start** (exit 2, nothing applied) if an applied migration file has
  changed since it ran, or if the database has migrations it doesn't know: an older
  image on a database a newer one migrated. That is the rollback case below.
- `python -m memory_layer.migrate --check` exits 1 if any migration is pending, and
  applies nothing.

## Rolling back

Migrations only go forward, and some change or drop columns. So:

- **No migration ran** (the new version had none pending): start the old image again.
- **A migration ran**: the old version may not work with the new schema. Restore the
  backup taken right before the upgrade (above, with step 4: forgets made since then
  are in the ledger and the receipts), then start the old image. Everything else
  written since the upgrade is lost, so roll back early or not at all.

## Changing the embedding model

Vectors from two models can't be compared, so the database records which model made
its vectors (the first readiness check records the configured one). After changing
`MEMORY_LAYER_EMBEDDING_MODEL`, `/health/ready` answers 503 (`embedding model changed`)
until every stored vector is rewritten:

```bash
docker compose stop api
docker compose run --rm api python -m memory_layer.reembed --check   # recorded vs configured, counts
docker compose run --rm api python -m memory_layer.reembed            # rewrite them all
docker compose up -d api
```

It re-embeds every memory, conversation turn and document chunk from its stored text,
the same way each was first embedded, then records the new model. Take a backup
first. Vectors are stored with 384 dimensions (`bge-small-en-v1.5`): a model with
another size needs a migration as well. Forgotten rows have no text and no vector, so
they stay as they are.

# memory_layer

**Memory your agent can justify.**

Agents that remember things about users can't say *why* they believe them, can't show
how a belief changed, and can't show what they did when asked to forget. memory_layer is
a self-hosted memory layer where every memory has a source, a version history, a score
breakdown, and a tamper-evident audit trail, and where forgetting comes with a receipt.

A receipt shows that the erasure is recorded in a log that can't be quietly changed,
and that memory_layer's own tables no longer hold the content. It doesn't reach backups,
your LLM provider, or copies your agent made. memory_layer is a tool, not a compliance
product, and nothing here is legal advice: see
[Privacy for deployers](docs/privacy-for-deployers.md).

**Who it's for.** Pre-1.0, built and measured by one developer. A good fit: one team's
agent, self-hosted on one server. Not yet: multi-tenant SaaS, or high search volume:
every search appends to one hash-chained audit log, and one API process measured about
345 searches a second (see [operations](docs/operations.md#running-it-in-production)). The packages aren't on PyPI or npm yet: install from this checkout.

> Status: every planned feature is built. On the full LoCoMo benchmark (all 10
> conversations, 1,540 questions), memory_layer with stored turns answered **69.6%**,
> against 72.7% for the whole conversation in the prompt and 52.4% for raw-turn
> retrieval, using about **1/17 of full context's prompt tokens**. That was with the
> older prompts (`extract-v6`, `classify-v2`); the v0.8.0 defaults answered **66.4%** on
> the same questions, and 66.6% when re-run without the evaluation's read marks: the
> drop is real and its cause is still open. Details under
> [Evaluation](docs/evaluation.md#evaluation). The optional entity graph (Neo4j) is built and measured:
> on this benchmark it doesn't improve recall.

## Quickstart

No LLM account needed to try it. With Docker running:

```bash
make try
```

That starts Postgres and the API, makes an API key, stores a fact, finds it by search,
shows where it came from, forgets the user and proves the forget receipt against the
hash-chained audit log, then prints the console's address and the key to paste in it.
The first run builds the image (a few minutes: it includes CPU-only PyTorch) and
downloads the embedding model (~130 MB); later runs take seconds.
[scripts/quickstart.sh](scripts/quickstart.sh) shows every request it makes.

Without an LLM, memory_layer keeps facts you extracted yourself (`facts` in
`/memories/add`) when nothing similar is stored yet. Extracting facts from messages,
and comparing a new fact with similar memories, need one; those requests answer 503
until it's set. To use one, put it in `.env` and restart the API:

```bash
cp .env.example .env     # set MEMORY_LAYER_OPENROUTER_API_KEY (free at openrouter.ai)
docker compose up -d --wait api
KEY=mr_...               # the key make try printed, or make one:
# docker compose exec api python -m memory_layer.keys create --name me --admin

curl -s localhost:8000/memories/add -H "Authorization: Bearer $KEY" \
  -H 'content-type: application/json' -d '{
  "user_id": "asha",
  "messages": [{"id": "m1", "role": "user", "content": "I moved to Pune last month."}]
}'
curl -s localhost:8000/memories/search -H "Authorization: Bearer $KEY" \
  -H 'content-type: application/json' -d '{"user_id": "asha", "query": "where does she live"}'
```

Two things to know before real data goes in:
- **Free models are for trying it with made-up data.** Every message is sent to the
  LLM, and free hosted models may log or train on prompts. Production mode refuses them;
  see [Privacy for deployers](docs/privacy-for-deployers.md) for which providers to use.
- **Use opaque user ids**, such as `acme:u_7f3a`, not names or emails. "asha" above is
  for readability. A forgotten user's id stays in the audit log, which can't be edited.

Free OpenRouter models come and go, and are often rate-limited upstream. If `add`
returns a 502 that mentions a 429, pick another model from
[openrouter.ai/models?q=free](https://openrouter.ai/models?q=free) and set
`MEMORY_LAYER_OPENROUTER_MODEL` in `.env`. Free accounts are also capped at 50 requests
a day (1,000 once you've bought 10 credits).

**Amazon Bedrock** instead (for example to spend AWS credits): set
`MEMORY_LAYER_LLM_PROVIDER=bedrock`, then `BEDROCK_MODEL` and `AWS_REGION` (the
standard AWS names work in `.env`; see `.env.example`). Credentials are either
`AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` in `.env`, or, if those are empty, the
normal AWS chain (`aws login`, `aws configure`, an instance role). Keys are held as
secrets in memory, handed only to boto3, and never logged. Amazon's own
Nova models are billed as plain Bedrock usage. Third-party models such as Claude are
billed through AWS Marketplace, which some promotional credits don't cover.

To use a local model through Ollama instead of OpenRouter, set
`MEMORY_LAYER_OPENROUTER_BASE_URL=http://host.docker.internal:11434/v1`,
`MEMORY_LAYER_OPENROUTER_MODEL` to an Ollama model name, and the API key to any non-empty
value. The client speaks the OpenAI-compatible API, so vLLM works the same way.

Development without Docker for the API:

```bash
docker compose up -d postgres
uv sync
uv run python -m memory_layer.migrate
uv run uvicorn memory_layer.main:app --reload
make check      # ruff, format, pyright, pytest: what CI runs (make help lists the rest)
```

Database tests skip if Postgres isn't up (`make check-ci` and CI fail instead).
No test touches the network: the LLM and the embedding model are faked.
See [CONTRIBUTING.md](CONTRIBUTING.md) for the rest, [SECURITY.md](SECURITY.md) to
report a vulnerability, and [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md).

## Python client

A separate, lightweight package (httpx and pydantic only; no PyTorch), sync and async,
Python 3.10+:

```bash
pip install ./clients/python      # from a checkout; "pip install memory-layer-client" once it is on PyPI
```

```python
from memory_layer_client import MemoryLayer

client = MemoryLayer(api_key="mr_...", base_url="http://localhost:8000")
client.add("I moved to Pune last month.", user_id="asha")
hit = client.search("where does she live", user_id="asha").hits[0]
print(hit.memory.text, hit.breakdown.score)

receipt = client.forget("asha", reason="erasure request, ticket 4411")
assert client.verify_audit(receipt).anchor.matches
```

Every endpoint in the [HTTP API](docs/api.md) has a method, and responses are typed. Errors map to exceptions
(`NotFoundError`, `PermissionDeniedError`, ...). See
[clients/python/README.md](clients/python/README.md). `tests/db/test_sdk_end_to_end.py`
runs the client against the real API, so its types can't drift from the server's.

## Documentation

| Page | What's in it |
| --- | --- |
| [HTTP API and keys](docs/api.md) | Every endpoint; API keys, user-id prefixes, rate limits |
| [How memory_layer works](docs/how-it-works.md) | Architecture, how `add` decides, how `search` ranks, profiles and reflection, the entity graph, bringing your own extraction, prefetch, unconfirmed facts, dates, commitments, forgetting, the audit log |
| [Poisoning defences and sensitive data](docs/safety.md) | Trust tiers, the write policy and quarantine, revert; card, Aadhaar, PAN and health screening |
| [Threat model](docs/threat-model.md) | What the poisoning defences stop, what they don't, and how it's measured |
| [Web pages, clients, imports and MCP](docs/integrations.md) | The inspector and console, TypeScript / LangChain / Vercel AI SDK, imports (Gmail), MCP for Claude Desktop and Cursor |
| [Evaluation](docs/evaluation.md) | LoCoMo results, method, how to run it, how it compares |
| [Limitations and deployment](docs/deployment.md) | What it doesn't do, and how I'd roll it out for a customer |
| [Privacy for deployers](docs/privacy-for-deployers.md) | Your role and the LLM provider's, what is stored and where it goes, settings for real data, answering access and erasure requests, what forget doesn't reach, and templates: sub-processors, a privacy notice, a risk assessment, a breach and deletion runbook |
| [Running it](docs/operations.md) | The production compose file and TLS proxy, backing up, restoring (and forgetting again whoever a restore brings back), upgrading and rolling back |

## License

Apache License 2.0. See [LICENSE](LICENSE).

# Contributing to memory_layer

Bug reports, fixes and measured improvements are welcome. For anything larger than a
fix, open an issue first, so we can agree on the approach before you write it.

Security problems: don't open a public issue. See [SECURITY.md](SECURITY.md).
Everyone taking part follows the [code of conduct](CODE_OF_CONDUCT.md).

## Set up

You need [uv](https://docs.astral.sh/uv/), Docker, and Node 20+ if you touch the
TypeScript client.

```bash
uv sync                       # server, dev tools, and the Python client (editable)
make db                       # Postgres on localhost:5433 (make db-graph adds Neo4j)
uv run python -m memory_layer.migrate
uvx pre-commit install        # fast checks on every commit
```

No LLM key is needed for the tests. An LLM is faked in tests (tests/fakes.py), and so
is the embedding model, and a test that tries to reach the network fails.

## Check your change

| Command | What it runs |
| --- | --- |
| `make check` | ruff, ruff format, pyright, pytest: what CI's main job runs |
| `make check-ci` | the same, but database and graph tests fail instead of skipping (needs `make db-graph`) |
| `make check-clients` | the Python client on your Python, the TypeScript client's build and tests |
| `make security` | the scanners from CI's security job (needs Docker) |
| `make fmt` | fix what ruff can |

CI also tests the Python client on 3.10–3.13 and the TypeScript client on Node 20,
22 and 24.

## Things the checks won't catch

- **Migrations are append-only.** Add the next numbered file in
  `src/memory_layer/migrations/`. Never edit one that has shipped: `migrate` applies each
  file once, by name, records its sha256, and refuses to run if a shipped file
  changed.
- **Migrations run against live traffic.** Each file is one transaction that waits at
  most 10 s for a lock. On big tables, build indexes with `CREATE INDEX CONCURRENTLY`,
  alone in a file whose first line is `-- memory_layer: no-transaction`. Change a column
  in two releases (add the new one and write both; then stop using the old one and
  drop it), so the previous version keeps working while containers roll over.
- **Migrations are tested on a real old database.** `tests/db/test_upgrade.py` loads
  v0.10.0's database (a dump made by that release's own code) and upgrades it, then
  checks the audit chain, search, export and forget. A migration that changes data
  should keep it passing. After a release, add a fixture for it the same way:
  `tests/fixtures/upgrade/make_fixture.py` says how.
- **The audit log is never rewritten.** It's hash-chained, and the database refuses
  UPDATE, DELETE and TRUNCATE on it (migration 0001). A change that needs old entries to look
  different needs a new action or a new field instead.
- **Prompts are versioned.** If you change an extraction or classification prompt's
  wording, add a new version in `src/memory_layer/memory/prompts.py`, and keep the old
  one word for word. The version is stored with each memory's provenance, and old
  evaluation runs depend on it.
- **Measured claims need numbers you can reproduce.** If a change moves recall or
  accuracy, include how you measured it, and say which data was used for tuning.
  conv-26, conv-30 and conv-41 are tuning data for LoCoMo. The poisoning cases in
  `evaluation/poisoning_cases.json` are development data, so new attacks should be
  written before a policy change and scored once.
- **Docs that name code are tested.** If you add an endpoint, MCP tool, setting or
  client method, tests/test_docs_drift.py and the client README tests will tell you
  which doc to update.

## Pull requests

- One logical change per pull request, with tests.
- Say what changed and why. For behaviour changes, say what a user of the API will
  notice.
- Bump versions together (server, both clients, plugin): a test checks they agree.

By contributing, you agree that your contribution is licensed under the
[Apache License 2.0](LICENSE).

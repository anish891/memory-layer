# Local checks. `make check` runs what CI's lint-and-test job runs
# (tests/test_docs_drift.py keeps the two in step).
#
# Database tests skip without Postgres; `make db` starts it. `make check-ci` fails
# instead of skipping, as CI does.

.DEFAULT_GOAL := help
.PHONY: help check check-ci check-clients check-connectors check-web check-all security image image-smoke try fmt db db-graph

TEST_DB := postgresql://memory_layer:memory_layer@localhost:5433/memory_layer

help:  ## List the targets
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  %-14s %s\n", $$1, $$2}'

check:  ## Lint, format check, type check and tests for the server
	uv run ruff check .
	uv run ruff format --check .
	SKIP=gitleaks,ruff-check,ruff-format uvx pre-commit==4.7.0 run --all-files
	uv run pyright
	uv run pyright -p pyrightconfig.tests.json
	uv run pytest --cov --cov-report=term:skip-covered

check-ci:  ## `check`, but database and graph tests fail instead of skipping
	REQUIRE_DB=1 REQUIRE_GRAPH=1 TEST_DATABASE_URL=$(TEST_DB) \
	TEST_NEO4J_URL=bolt://localhost:7687 TEST_NEO4J_PASSWORD=memory-layer-dev \
	$(MAKE) check

check-clients:  ## Python and TypeScript clients
	cd clients/python && uvx ruff==0.17.6 check . && uvx ruff==0.17.6 format --check .
	cd clients/python && uv run --isolated --with pytest --with anyio \
		--with langchain-core --with mcp --with-editable . pytest
	cd clients/typescript && npm ci && npm run build && npm test

check-connectors:  ## The Gmail, web and Drive connectors
	for c in gmail web gdrive; do \
		(cd connectors/$$c && uvx ruff==0.17.6 check . && uvx ruff==0.17.6 format --check . \
		&& uv run --isolated --with pytest --with-editable . pytest \
		&& uv run --isolated --with pyright==1.1.414 --with-editable . pyright src) || exit 1; \
	done

check-web:  ## The console and inspector: ESLint and runtime tests (jsdom)
	cd tests/web && npm ci && npm run lint && npm test

check-all: check check-clients check-connectors check-web  ## Everything above

security:  ## The scanners CI's security job runs (needs Docker for osv-scanner and gitleaks)
	uv export --frozen --no-hashes --all-groups --no-emit-project --no-emit-local \
		-o .requirements-audit.txt
	uvx pip-audit==2.10.1 -r .requirements-audit.txt --no-deps --disable-pip; \
		status=$$?; rm -f .requirements-audit.txt; exit $$status
	cd clients/typescript && npm audit --audit-level=high
	cd tests/web && npm audit --audit-level=high
	uvx bandit==1.9.4 -q -r src clients/python/src connectors/gmail/src connectors/web/src connectors/gdrive/src evaluation -ll
	uvx semgrep==1.188.0 scan --metrics=off --error \
		--config p/python --config p/typescript --config p/javascript --config p/dockerfile \
		--config p/secrets \
		--exclude-rule python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query \
		--exclude-rule python.lang.compatibility.python37.python37-compatibility-importlib2
	docker run --rm -v "$$PWD:/src" -w /src \
		ghcr.io/google/osv-scanner@sha256:a70ffffc2bfd33482953e5d6b64c6fcdb30239717a07b0f0d3ab2859ce3e4cde \
		scan source --config .security/osv-scanner.toml \
		--lockfile uv.lock --lockfile clients/typescript/package-lock.json \
		--lockfile tests/web/package-lock.json
	docker run --rm -v "$$PWD:/repo" \
		ghcr.io/gitleaks/gitleaks@sha256:c00b6bd0aeb3071cbcb79009cb16a60dd9e0a7c60e2be9ab65d25e6bc8abbb7f \
		git /repo --redact --no-banner
	uvx zizmor==1.33.1 --config .github/zizmor.yml --min-severity medium .github/workflows

image:  ## Build the production image and fail on fixable HIGH/CRITICAL CVEs (as CI does)
	docker build -t memory_layer:local .
	docker run --rm -v /var/run/docker.sock:/var/run/docker.sock \
		aquasec/trivy@sha256:6c905f47039ccead7e05e9c452b9a880e02d5a410d7eb6b70fa71fd9f7f54a36 \
		image --scanners vuln --severity HIGH,CRITICAL --ignore-unfixed --exit-code 1 \
		memory_layer:local

image-smoke:  ## Build the image, start it on a scratch database, use it as a deployment does
	docker build -t memory_layer:local .
	docker compose up -d --wait postgres
	docker compose exec -T postgres dropdb -U memory_layer --if-exists memory_layer_smoke
	docker compose exec -T postgres createdb -U memory_layer memory_layer_smoke
	docker rm -f memory-layer-smoke 2>/dev/null || true
	docker run -d --name memory-layer-smoke -p 8780:8000 \
		-e MEMORY_LAYER_DATABASE_URL=postgresql://memory_layer:memory_layer@host.docker.internal:5433/memory_layer_smoke \
		memory_layer:local
	for _ in $$(seq 90); do \
		[ "$$(docker inspect -f '{{.State.Health.Status}}' memory-layer-smoke)" = healthy ] && break; \
		sleep 2; \
	done
	scripts/smoke_image.sh memory-layer-smoke http://localhost:8780; status=$$?; \
		docker rm -f memory-layer-smoke >/dev/null; \
		docker compose exec -T postgres dropdb -U memory_layer --if-exists memory_layer_smoke; \
		exit $$status

fmt:  ## Fix lint and formatting where ruff can
	uv run ruff check --fix .
	uv run ruff format .

try:  ## Start it and walk through add, search, explain, forget and verify (no LLM needed)
	scripts/quickstart.sh

db:  ## Start Postgres (host port 5433)
	docker compose up -d --wait postgres

db-graph:  ## Start Postgres and Neo4j
	docker compose --profile graph up -d --wait postgres neo4j

"""Runtime settings, read from environment variables prefixed with MEMORY_LAYER_."""

from functools import lru_cache
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import AliasChoices, BaseModel, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from memory_layer.memory.prompts import EXTRACT_VERSION
from memory_layer.memory.sensitive import SensitiveDataPolicy


class ScoreWeights(BaseModel):
    """Weights for the search ranking formula. They must sum to 1 so scores stay in 0..1."""

    # Chosen with evaluation/retrieval_recall.py on LoCoMo conv-30 and conv-41 (so
    # those two are tuning data from here on): adding keyword and entity raised how
    # often a question's evidence was among the 10 memories returned by about 2 points.
    cosine: float = 0.45
    recency: float = 0.1
    confidence: float = 0.1
    graph: float = 0.05
    keyword: float = 0.25
    entity: float = 0.05
    # The cross-encoder's score (MEMORY_LAYER_RERANK_MODEL). 0 unless a model is set:
    # turning it on means taking this weight from the others so they still sum to 1.
    rerank: float = 0.0

    @model_validator(mode="after")
    def _weights_sum_to_one(self) -> "ScoreWeights":
        total = (
            self.cosine
            + self.recency
            + self.confidence
            + self.graph
            + self.keyword
            + self.entity
            + self.rerank
        )
        if abs(total - 1.0) > 1e-6:
            raise ValueError(f"score weights must sum to 1.0, got {total:.4f}")
        return self


class ChunkScoreWeights(ScoreWeights):
    """Weights for ranking document chunks. Chunks have no extracted entities and no
    graph links, and every chunk's confidence is 1.0 (so weighting it would only shift
    every score alike). Not tuned yet: the document evaluation is where they get measured."""

    cosine: float = 0.65
    recency: float = 0.05
    confidence: float = 0.0
    graph: float = 0.0
    keyword: float = 0.3
    entity: float = 0.0


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="MEMORY_LAYER_",
        env_file=".env",
        env_nested_delimiter="__",
        extra="ignore",
        populate_by_name=True,  # Settings(bedrock_model=...) still works despite aliases
    )

    # "production" refuses to start with the development defaults below (the database
    # and Neo4j passwords, auth turned off): a deployment that forgot to set them fails
    # at once instead of running on credentials published in this repository.
    environment: Literal["development", "production"] = "development"
    # Whose "today" extraction uses for "yesterday" and due dates when a message has no
    # timestamp: an IANA zone such as Asia/Kolkata. Unset: the server's own (BE-012).
    timezone: str | None = None
    # Swagger UI at /docs and ReDoc at /redoc load their JavaScript from a CDN, on the
    # same origin as the console, whose tab keeps its key in sessionStorage (FE-004).
    # Unset: on in development, off in production. /openapi.json is served either way.
    api_docs: bool | None = None

    # Logs: every line to stderr with its request's id; "json" for one JSON object per
    # line (for a log collector), "text" for people. The access log names routes as
    # declared (/scopes/{user_id}/forget), never the user ids in the path.
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    log_format: Literal["text", "json"] = "text"

    database_url: str = "postgresql://memory_layer:memory_layer@localhost:5433/memory_layer"
    # The image applies pending migrations when it starts (python -m memory_layer.migrate
    # --if-enabled). With several API containers, turn this off and run the migration
    # once, as its own step (docs/operations.md#upgrading).
    auto_migrate: bool = True
    # How long a migration waits for a table lock before failing (0: as long as it
    # takes). Waiting holds up every request queued behind it; failing doesn't.
    migration_lock_timeout_seconds: float = Field(default=10.0, ge=0)
    # Most connections the API keeps open to Postgres.
    db_pool_size: int = Field(default=10, ge=1)

    # Entity graph in Neo4j; optional. Postgres stays the source of truth, and the
    # graph can be rebuilt from it at any time (python -m memory_layer.graph_rebuild).
    graph_enabled: bool = False
    neo4j_url: str = "bolt://localhost:7687"
    neo4j_user: str = "neo4j"
    neo4j_password: SecretStr = SecretStr("memory-layer-dev")
    # Keeps separate deployments (or evaluation runs) apart inside one Neo4j.
    graph_namespace: str = "memory_layer"

    embedding_model: str = "BAAI/bge-small-en-v1.5"
    # The model's Hugging Face revision (a commit sha). Unset: the default model is
    # pinned (model_cpu.PINNED_REVISIONS); another model loads its latest.
    embedding_revision: str | None = Field(default=None, pattern=r"^[0-9a-f]{7,40}$")

    # "openrouter" covers any OpenAI-compatible API (OpenRouter, Ollama, vLLM).
    llm_provider: Literal["openrouter", "bedrock"] = "openrouter"

    # A secret like the others: never in a repr, a log line or an error (DX-014).
    openrouter_api_key: SecretStr | None = None
    openrouter_model: str = "nvidia/nemotron-3.5-super-vl:free"
    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    # Free OpenRouter models (ids ending ":free") are served by providers that may log or
    # train on prompts, which here are what end users told the agent. Production refuses
    # them unless this is true.
    allow_free_models: bool = False
    # OpenRouter's data policy for the providers it routes to: "deny" uses only providers
    # that don't keep or train on prompts (few free models have one). Unset means deny in
    # production and allow in development. Sent only to openrouter.ai, not to Ollama/vLLM.
    openrouter_data_collection: Literal["allow", "deny"] | None = None
    llm_timeout_seconds: float = 60.0
    # The most an LLM reply may run to, in tokens (AI-006). Extraction from a long
    # session can list 40+ facts: at 2048 a reply was cut off mid-JSON (LoCoMo conv-26).
    # Only tokens produced are billed. Lower it for a server or model that allows less.
    llm_max_output_tokens: int = Field(default=8192, ge=256)
    # All the LLM work one API request may do (calls, retries, waits for a throttled
    # provider), in seconds; 0 for no limit. Past it the request stops and says so: an
    # add keeps the facts it wrote, a document leaves unread chunks for the next send.
    # Keep it under your proxy's timeout, so clients get the answer rather than a 504.
    llm_request_budget_seconds: float = Field(default=300.0, ge=0)
    # Requests that call the LLM, at most this many at once per API process (0: no
    # limit); more get 503 with Retry-After. Each holds a worker thread while the LLM
    # works, and the process has 40: this keeps the rest for search and health checks.
    llm_max_concurrent_requests: int = Field(default=8, ge=0)

    # Bedrock. These also accept the standard unprefixed AWS names, so an existing
    # AWS_* block in .env works as-is. Without keys, the normal AWS credential chain
    # (aws login, ~/.aws profile, instance role) is used.
    bedrock_model: str = Field(
        default="us.amazon.nova-pro-v1:0",
        validation_alias=AliasChoices("MEMORY_LAYER_BEDROCK_MODEL", "BEDROCK_MODEL"),
    )
    bedrock_region: str = Field(
        default="us-east-1",
        validation_alias=AliasChoices("MEMORY_LAYER_BEDROCK_REGION", "AWS_REGION"),
    )
    aws_profile: str | None = Field(
        default=None, validation_alias=AliasChoices("MEMORY_LAYER_AWS_PROFILE", "AWS_PROFILE")
    )
    aws_access_key_id: SecretStr | None = Field(default=None, validation_alias="AWS_ACCESS_KEY_ID")
    aws_secret_access_key: SecretStr | None = Field(
        default=None, validation_alias="AWS_SECRET_ACCESS_KEY"
    )
    aws_session_token: SecretStr | None = Field(default=None, validation_alias="AWS_SESSION_TOKEN")

    @field_validator(
        "aws_access_key_id",
        "aws_secret_access_key",
        "aws_session_token",
        "aws_profile",
        mode="before",
    )
    @classmethod
    def _blank_is_unset(cls, value):
        # "AWS_SESSION_TOKEN=" in .env means "no token", not an empty token.
        return None if isinstance(value, str) and not value.strip() else value

    # Every request needs an API key (python -m memory_layer.keys). Turn off only for
    # local development: without it anyone who can reach the API can read and forget
    # anything.
    auth_required: bool = True
    # Requests a minute per API key (per client address when auth is off), and of those,
    # requests that call the LLM (add, profile refresh, reflect). 0 turns a limit off.
    # Counted per API process: N workers allow N times these.
    rate_limit_per_minute: int = Field(default=600, ge=0)
    llm_rate_limit_per_minute: int = Field(default=30, ge=0)
    # Requests with a missing or wrong key, per client address, before they get 429
    # instead of 401. Requests with a valid key are never counted or refused by it.
    auth_failures_per_minute: int = Field(default=30, ge=0)
    # Largest request body accepted (413 above it), checked before the body is read and
    # before the key is checked. The default fits the largest valid add in plain text.
    max_request_bytes: int = Field(default=16 * 1024 * 1024, ge=1024)
    # GET /audit/verify without since_seq reads the whole log. For this many seconds after
    # one that passed, the next is answered from it plus a check of what was added since,
    # and only one runs at a time per process (0: every request reads everything).
    audit_verify_reuse_seconds: float = Field(default=300.0, ge=0)
    # Run background jobs left waiting (memory/jobs.py) in a thread of the API. Turn it
    # off to run `python -m memory_layer.worker` as a process of its own instead.
    job_worker: bool = True
    # Load the embedding model when the API starts, in the background, instead of on the
    # first search (which then waited half a minute); /health/ready reports its state.
    warm_models: bool = True
    # Serve the MCP tools at /mcp (streamable HTTP, same keys as the API), so MCP
    # clients such as coding agents connect with a URL instead of installing anything.
    mcp_http_enabled: bool = True
    # Offer the MCP tools that erase or undo memory (forget_user, revert_sources,
    # disconnect_connector) at /mcp. Off by default: text an agent reads could talk it
    # into calling them. The API routes themselves are unaffected.
    mcp_destructive_tools: bool = False
    # Highest trust a write through the MCP tools gets, whatever role the agent gives a
    # turn: an agent can be steered by what it reads, so its word that "the user said
    # this" is the agent's. "agent" (default): believed, but labelled as from the agent,
    # and standing orders to the AI are quarantined. "external": held unconfirmed until
    # the user confirms. "user": the agent's labels are taken as given.
    mcp_trust: Literal["user", "agent", "external"] = "agent"

    # An add's messages are read in windows of about this many characters (~4 per
    # token), one extraction call each: a whole long conversation in one prompt asks
    # for more facts than a reply holds. Each window repeats the one before's last
    # message, for context.
    extraction_window_chars: int = Field(default=24_000, ge=2_000)

    # Keep the messages each add was given (searchable, erased by forget). Extraction
    # drops episodic detail that later questions often need; the turns keep it.
    keep_turns: bool = True

    # Retention (memory/retention.py). How often the API turns what's due into
    # tombstones: memories and documents past expires_at, and whatever the settings
    # below reach. 0: never, so `python -m memory_layer.expire` must run on a schedule.
    expire_every_minutes: float = Field(default=15.0, ge=0)
    # Each off unless set. Forget memories no search has returned in this many days
    # (or, never returned, made that long ago); session memories this old; and kept
    # turns this old.
    retention_idle_days: int | None = Field(default=None, ge=1)
    retention_session_days: int | None = Field(default=None, ge=1)
    retention_turn_days: int | None = Field(default=None, ge=1)

    # Write policy (memory poisoning). Facts that read like instructions to the agent
    # are quarantined; facts from tool output and documents are stored with this status.
    write_policy_enabled: bool = True
    external_fact_status: Literal["unconfirmed", "active", "quarantined"] = "unconfirmed"
    # Sensitive data (memory/sensitive.py): per category, tag, redact, block or off,
    # e.g. MEMORY_LAYER_SENSITIVE_DATA__HEALTH=block.
    sensitive_data: SensitiveDataPolicy = SensitiveDataPolicy()

    # Extraction prompt for new facts (extract-v5 by default). extract-v8, opt-in, adds
    # temporary facts (valid_until).
    extract_version: str = EXTRACT_VERSION

    min_fact_confidence: float = Field(default=0.5, ge=0.0, le=1.0)
    similar_memories_k: int = Field(default=5, ge=1)
    # A contradiction marks both memories "conflicted" (instead of letting the new one
    # win) when their confidences are within this margin of each other.
    conflict_confidence_margin: float = Field(default=0.15, ge=0.0, le=1.0)
    score_weights: ScoreWeights = ScoreWeights()
    # The same formula for document chunks (chunks_k), with their own weights.
    chunk_score_weights: ChunkScoreWeights = ChunkScoreWeights()
    # Search re-ranks this many nearest neighbours with the full formula.
    search_candidate_pool: int = Field(default=50, ge=1)
    # CPU for the local models (model_cpu.py): torch threads per model call, and how
    # many calls run at once (unset: the cores this process may use / model_threads).
    model_threads: int = Field(default=2, ge=1)
    model_concurrency: int | None = Field(default=None, ge=1)
    # Stored turns are ranked by (1 - w) * similarity + w * keyword match.
    # 0.25 raised evidence recall in the 10 turns returned by 5-8 points on LoCoMo
    # conv-30 and conv-41 (tuning data, like the score weights).
    turn_keyword_weight: float = Field(default=0.25, ge=0.0, le=1.0)
    # A memory nobody has touched for this long gets half the recency signal.
    recency_half_life_days: float = Field(default=30.0, gt=0)
    # Second-stage ranking (memory_layer/rerank.py): a cross-encoder re-scores the best
    # candidates the formula found, e.g. cross-encoder/ms-marco-MiniLM-L-6-v2. Off when
    # unset. Its score is the "rerank" signal, weighted by score_weights.rerank for
    # memories and by turn_rerank_weight for turns; at least one must be above 0.
    rerank_model: str | None = None
    rerank_revision: str | None = Field(default=None, pattern=r"^[0-9a-f]{7,40}$")
    # How many of the formula's best memories (and turns) the cross-encoder re-scores,
    # whatever k is: a search asking for more returns the rest after them, in the
    # formula's order. Bounds the model's work per search.
    rerank_candidates: int = Field(default=30, ge=1, le=200)
    # Stored turns, when a rerank model is set: (1 - w) * the turn score above + w * rerank.
    turn_rerank_weight: float = Field(default=0.0, ge=0.0, le=1.0)

    # Documents (POST /documents). Larger files, or files whose text is longer, get
    # 413. Chunk sizes are approximate tokens (about 4 characters each).
    document_max_bytes: int = Field(default=10 * 1024 * 1024, ge=1024)
    document_max_chars: int = Field(default=1_000_000, ge=1000)
    document_max_pdf_pages: int = Field(default=500, ge=1)
    # Bounds on the work a small hostile file can cause (413 above them): the size a
    # DOCX unpacks to, checked before it is parsed, and the time spent reading a PDF.
    document_max_unpacked_bytes: int = Field(default=50 * 1024 * 1024, ge=1024)
    document_max_extract_seconds: float = Field(default=60.0, gt=0)
    chunk_target_tokens: int = Field(default=500, ge=50, le=4000)
    chunk_overlap_tokens: int = Field(default=50, ge=0, le=1000)
    # Learning facts from documents: chunks per extraction call, and at most this many
    # chunks per ingest (the rest are extracted when the document is sent again).
    document_extract_chunks_per_call: int = Field(default=4, ge=1, le=20)
    document_max_extract_chunks: int = Field(default=200, ge=1)
    # Facts that only an earlier version of a document stated, once a new version no
    # longer does: flag them (still believed, until confirmed or rejected) or revert
    # them (the versions they replaced come back).
    document_changed_facts: Literal["flag", "revert"] = "flag"

    @field_validator("timezone")
    @classmethod
    def _known_zone(cls, value: str | None) -> str | None:
        if value is not None:
            try:
                ZoneInfo(value)
            except (ZoneInfoNotFoundError, ValueError) as exc:
                raise ValueError(f"unknown time zone {value!r} (an IANA name)") from exc
        return value

    @model_validator(mode="after")
    def _overlap_smaller_than_chunk(self) -> "Settings":
        if self.chunk_overlap_tokens >= self.chunk_target_tokens:
            raise ValueError("MEMORY_LAYER_CHUNK_OVERLAP_TOKENS must be below the chunk target")
        return self

    @model_validator(mode="after")
    def _rerank_model_and_weights_agree(self) -> "Settings":
        weighted = self.score_weights.rerank > 0 or self.turn_rerank_weight > 0
        if self.rerank_model and not weighted:
            raise ValueError(
                "MEMORY_LAYER_RERANK_MODEL is set but nothing uses it: give it weight with "
                "MEMORY_LAYER_SCORE_WEIGHTS__RERANK or MEMORY_LAYER_TURN_RERANK_WEIGHT"
            )
        if weighted and not self.rerank_model:
            raise ValueError("a rerank weight is set but MEMORY_LAYER_RERANK_MODEL is not")
        if self.chunk_score_weights.rerank > 0:
            raise ValueError("document chunks are not re-ranked: chunk rerank weight must be 0")
        return self

    @model_validator(mode="after")
    def _no_dev_defaults_in_production(self) -> "Settings":
        if self.environment != "production":
            return self
        problems = []
        if not self.auth_required:
            problems.append("MEMORY_LAYER_AUTH_REQUIRED is false")
        if _DEV_DB_CREDENTIALS in self.database_url:
            problems.append("MEMORY_LAYER_DATABASE_URL uses the development password")
        if self.graph_enabled and self.neo4j_password.get_secret_value() == _DEV_NEO4J_PASSWORD:
            problems.append("MEMORY_LAYER_NEO4J_PASSWORD is the development password")
        if (
            self.llm_provider == "openrouter"
            and self.openrouter_model.endswith(":free")
            and not self.allow_free_models
        ):
            problems.append(
                "MEMORY_LAYER_OPENROUTER_MODEL is a free model, whose providers may keep "
                "prompts (set MEMORY_LAYER_ALLOW_FREE_MODELS=true to accept that)"
            )
        if problems:
            raise ValueError("not starting in production: " + "; ".join(problems))
        return self

    @property
    def openrouter_data_policy(self) -> Literal["allow", "deny"]:
        if self.openrouter_data_collection is not None:
            return self.openrouter_data_collection
        return "deny" if self.environment == "production" else "allow"


_DEV_DB_CREDENTIALS = "//memory_layer:memory_layer@"
_DEV_NEO4J_PASSWORD = "memory-layer-dev"


@lru_cache
def get_settings() -> Settings:
    return Settings()

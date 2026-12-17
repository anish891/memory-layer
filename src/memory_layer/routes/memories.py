import hashlib
import json
import threading
from collections.abc import Iterable
from dataclasses import replace
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from memory_layer_client.mcp import VIA_HEADER, VIA_MCP
from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator

from memory_layer.auth import Principal
from memory_layer.config import get_settings
from memory_layer.connections import Sessions
from memory_layer.db import Caller, DBSession, LLMCaller, OnDemand, charge_expensive
from memory_layer.embeddings import Embedder, SentenceTransformerEmbedder
from memory_layer.graph_rebuild import graph_from_settings
from memory_layer.llm.client import LLMError
from memory_layer.llm.factory import LLMNotConfigured, UnconfiguredLLM, build_llm, llm_status
from memory_layer.memory import gating, policy, updates
from memory_layer.memory.filters import validate_where
from memory_layer.memory.forget import MemoryForgetReceipt, forget_memory
from memory_layer.memory.graph import GraphError, GraphStore, NoGraph
from memory_layer.memory.inspect import (
    DEFAULT_ACCESSES,
    MAX_ACCESSES,
    Explanation,
    History,
    explain,
    history,
)
from memory_layer.memory.items import NotAnOpenItem, close_item
from memory_layer.memory.models import (
    PROJECT_KEY,
    AddResult,
    ClientFact,
    ListOrder,
    MemoryKind,
    MemoryRecord,
    Message,
    Scope,
    UtcDatetime,
    check_metadata_size,
    project_condition,
    project_of,
    refuse_nul,
)
from memory_layer.memory.policy import Trust
from memory_layer.memory.search import MemorySearcher, SearchResult, SearchSpec, new_access_log
from memory_layer.memory.write import MemoryWriter
from memory_layer.rerank import Reranker, reranker_from_settings

router = APIRouter(prefix="/memories", tags=["memories"])


# --- Request bodies -------------------------------------------------------------------

# One add is one LLM prompt plus a comparison per fact, so its size is capped: an
# unbounded body would let any key run up the LLM bill or tie up a worker. These are
# far above a real conversation turn batch.
MAX_MESSAGES_PER_ADD = 500
MAX_FACTS_PER_ADD = 200
MAX_MESSAGE_CHARS = 20_000
# All of an add's (or an import's) messages together: about 50,000 tokens, read in
# extraction windows (MEMORY_LAYER_EXTRACTION_WINDOW_CHARS). Without it, 500 messages of
# 20,000 characters would be 10 million.
MAX_ADD_CHARS = 200_000


def check_total_chars(messages: "list[MessageIn] | None") -> None:
    total = sum(len(m.content) for m in messages or [])
    if total > MAX_ADD_CHARS:
        raise ValueError(
            f"the messages hold {total} characters; at most {MAX_ADD_CHARS} per request: "
            "send a long conversation in several adds"
        )


# A search query is embedded and matched word by word: CPU grows with its length.
MAX_QUERY_CHARS = 20_000
# User, agent and session ids (the same cap imports and app events use).
MAX_ID_CHARS = 200


PROJECT_FIELD = Field(
    default=None,
    min_length=1,
    max_length=MAX_ID_CHARS,
    description="A project (e.g. a git repository, github.com/owner/repo): only its "
    "memories and those in no project. On add, the facts learned are tagged with it "
    "(metadata.project) and compared only with that project's memories and untagged "
    "ones, so one project can't replace another's facts.",
)


class ScopeFields(BaseModel):
    user_id: str | None = Field(default=None, max_length=MAX_ID_CHARS)
    agent_id: str | None = Field(default=None, max_length=MAX_ID_CHARS)
    session_id: str | None = Field(default=None, max_length=MAX_ID_CHARS)

    def scope(self) -> Scope:
        try:
            return Scope(user_id=self.user_id, agent_id=self.agent_id, session_id=self.session_id)
        except ValidationError as exc:
            raise HTTPException(422, exc.errors()[0]["msg"]) from exc


class MessageIn(BaseModel):
    id: str | None = Field(
        default=None,
        min_length=1,
        max_length=MAX_ID_CHARS,
        # No control characters: a line break in an id could forge a log line (SEC-010).
        pattern=r"^[^\x00-\x1f\x7f]+$",
        description="Your message id. Without one, an id is made from the message, its "
        "position and the scope, so retrying the same add stores nothing twice.",
    )
    role: str = Field(description="'user', 'assistant', or the speaker's name.")
    content: str = Field(max_length=MAX_MESSAGE_CHARS)
    timestamp: str | None = Field(
        default=None, description="When it was said, e.g. '2023-05-08 13:56'. Optional."
    )
    source: Literal["user", "agent", "external"] | None = Field(
        default=None,
        description="Where the text came from, if the role doesn't say: 'external' for "
        "tool output or a document the agent read. Facts from external text are held "
        "unconfirmed. Read from the role otherwise ('tool' is external).",
    )

    _no_nul = field_validator("id", "role", "content", "timestamp", mode="after")(refuse_nul)


class AddRequest(ScopeFields):
    """Either messages (memory_layer extracts the facts) or facts (you extracted them)."""

    messages: list[MessageIn] | None = Field(
        default=None, min_length=1, max_length=MAX_MESSAGES_PER_ADD
    )
    facts: list[ClientFact] | None = Field(
        default=None,
        min_length=1,
        max_length=MAX_FACTS_PER_ADD,
        description="Facts you extracted yourself, with their kind, metadata and status. "
        "They skip extraction but are still compared with existing memories.",
    )
    observed_at: UtcDatetime | None = Field(
        default=None,
        description="When the conversation took place, with its time zone. Messages "
        "without their own timestamp are dated with it, so 'yesterday', due dates and "
        "how long a fact holds are worked out from it. Defaults to now: set it when "
        "importing past conversations.",
    )
    project: str | None = PROJECT_FIELD

    _no_nul_project = field_validator("project", mode="after")(refuse_nul)

    @model_validator(mode="after")
    def _messages_or_facts(self) -> "AddRequest":
        if (self.messages is None) == (self.facts is None):
            raise ValueError("send either messages or facts, not both")
        check_total_chars(self.messages)
        if self.observed_at is not None and self.messages is None:
            raise ValueError("observed_at dates messages; facts carry their own dates")
        for fact in self.facts or []:
            theirs = project_of(fact.metadata)
            if self.project and theirs and theirs != self.project:
                raise ValueError(
                    f"a fact's metadata.project ({theirs!r}) differs from project "
                    f"({self.project!r})"
                )
        return self

    def tagged_facts(self) -> list[ClientFact]:
        """The facts, each tagged with the request's project unless it names one."""
        if not self.project:
            return list(self.facts or [])
        return [
            fact.model_copy(update={"metadata": {PROJECT_KEY: self.project, **fact.metadata}})
            for fact in self.facts or []
        ]


class SearchRequest(ScopeFields):
    query: str | None = Field(
        default=None,
        min_length=1,
        max_length=MAX_QUERY_CHARS,
        description="Text to rank by. Leave out to list by filters only (no scores).",
    )
    k: int = Field(default=10, ge=1, le=100)
    include_history: bool = Field(
        default=False, description="Also return superseded versions, not just current beliefs."
    )
    kinds: list[MemoryKind] | None = Field(
        default=None, description='Only these kinds, e.g. ["commitment", "complaint"].'
    )
    open_items_only: bool = Field(
        default=False, description="Only commitments and complaints that are still open."
    )
    include_unconfirmed: bool = Field(
        default=True,
        description="Include unconfirmed facts (from an untrusted source, or sent as "
        "unconfirmed), flagged by their status, so the agent can ask about them. False to "
        "leave them out.",
    )
    metadata: dict[str, Any] | None = Field(
        default=None,
        description='Only memories whose metadata contains this, e.g. {"status": "open"}.',
    )
    where: dict[str, Any] | None = Field(
        default=None,
        description="Conditions on metadata keys, with operators eq, ne, gt, gte, lt, lte, "
        "in, nin, contains, icontains, exists, combined with and/or/not. A dotted key "
        'reaches into objects. E.g. {"priority": {"gte": 2}, "or": [{"status": "open"}, '
        '{"due_at": {"lt": "2026-12-31"}}]}. Values compare as JSON: numbers with numbers, '
        "strings with strings (ISO dates sort correctly).",
        examples=[{"priority": {"gte": 2}, "region": {"in": ["north", "west"]}}],
    )
    turns_k: int = Field(
        default=0,
        ge=0,
        le=50,
        description="Also return this many of the conversation turns closest to the "
        "query (needs a query). Turns hold details extraction leaves out.",
    )
    chunks_k: int = Field(
        default=0,
        ge=0,
        le=50,
        description="Also return this many of the document chunks closest to the query "
        "(needs a query), in `chunks`, each with its document, offsets and score "
        "breakdown. Filters that apply to chunks: scope, trust, sensitivity, as_of and "
        "include_quarantined. Without it the response has no `chunks` key at all.",
    )
    include_sources: list[Literal["memories", "turns", "chunks"]] = Field(
        default=["memories", "turns", "chunks"],
        min_length=1,
        description='What to return: e.g. ["chunks"] to search documents only (no memory '
        "hits even with k). Turns and chunks still need turns_k and chunks_k.",
    )
    include_quarantined: bool = Field(
        default=False,
        description="Also return facts (and document chunks) the write policy quarantined "
        "(flagged by status), e.g. to review them.",
    )
    trust: list[Literal["user", "agent", "external", "app", "derived"]] | None = Field(
        default=None, description='Only memories from these sources, e.g. ["user"].'
    )
    sensitivity: list[Literal["payment_card", "aadhaar", "pan", "health"]] | None = Field(
        default=None,
        description="Only memories screening labelled with any of these categories.",
    )
    exclude_sensitivity: list[Literal["payment_card", "aadhaar", "pan", "health"]] | None = Field(
        default=None,
        description='Leave out memories labelled with any of these, e.g. ["health"] '
        "for an agent that must not see health details.",
    )
    as_of: UtcDatetime | None = Field(
        default=None,
        description="What was believed at this moment: memories recorded by then whose "
        "validity covered it, including versions replaced since. Turns said by then.",
    )
    valid_at: UtcDatetime | None = Field(
        default=None,
        description="What was true at this moment, by when each fact was said, whenever "
        "memory_layer learned it: for imported history. as_of asks what memory_layer "
        "believed then; the two can be combined.",
    )
    order_by: ListOrder = Field(
        default="created_at",
        description="For listings without a query: newest first, or soonest due first "
        "(metadata due_at, or due_date).",
    )
    project: str | None = PROJECT_FIELD

    _no_nul_project = field_validator("project", mode="after")(refuse_nul)

    @field_validator("where")
    @classmethod
    def _where_is_valid(cls, where: dict[str, Any] | None) -> dict[str, Any] | None:
        return validate_where(where)

    def spec(self) -> SearchSpec:
        return SearchSpec(
            scope=self.scope(),
            query=self.query,
            k=self.k,
            include_history=self.include_history,
            include_unconfirmed=self.include_unconfirmed,
            kinds=self.kinds,
            metadata=self.metadata,
            where=_and(self.where, project_condition(self.project)),
            open_items_only=self.open_items_only,
            order_by=self.order_by,
            turns_k=self.turns_k,
            chunks_k=self.chunks_k,
            include_sources=tuple(dict.fromkeys(self.include_sources)),
            include_quarantined=self.include_quarantined,
            trust=self.trust,
            as_of=self.as_of,
            valid_at=self.valid_at,
            sensitivity=self.sensitivity,
            exclude_sensitivity=self.exclude_sensitivity,
        )


class NamedSearch(SearchRequest):
    name: str = Field(min_length=1, max_length=64, description="Key for this result.")


class BatchSearchRequest(BaseModel):
    queries: list[NamedSearch] = Field(min_length=1, max_length=20)

    @model_validator(mode="after")
    def _unique_names(self) -> "BatchSearchRequest":
        names = [q.name for q in self.queries]
        if len(names) != len(set(names)):
            raise ValueError("query names must be unique")
        return self


class BatchSearchResult(BaseModel):
    results: dict[str, SearchResult]


class ConfirmRequest(BaseModel):
    source_message_id: str | None = Field(
        default=None, description="The message in which the person confirmed it."
    )
    source_excerpt: str | None = Field(default=None, max_length=2000)
    actor: str = Field(default="api", max_length=100, description="Who confirmed it.")


class RejectRequest(BaseModel):
    actor: str = Field(default="api", max_length=100)


class PatchRequest(BaseModel):
    metadata: dict[str, Any] | None = Field(
        default=None,
        description="Merged into the memory's metadata; a key set to null is removed.",
    )
    expires_at: UtcDatetime | None = Field(
        default=None, description="Set to change expiry; send null to clear it."
    )
    actor: str = Field(default="api", max_length=100)
    reason: str | None = Field(
        default=None, max_length=500, description="For the audit log; kept forever."
    )

    _small_metadata = field_validator("metadata", mode="after")(check_metadata_size)


class CloseRequest(BaseModel):
    note: str | None = Field(
        default=None,
        max_length=1000,
        description="Optional, e.g. how it was resolved. Erased if the user is forgotten.",
    )


# --- Shared components, built once per app on first use --------------------------------

# These dependencies are sync, so FastAPI runs them in a thread pool: without a lock,
# the first requests after a start could each build their own (loading the embedding
# model twice, or opening a Neo4j driver that is never closed).
_building = threading.Lock()


def app_embedder(app: Any) -> Embedder:
    """One instance per app, so the embedding model loads once."""
    with _building:
        if getattr(app.state, "embedder", None) is None:
            app.state.embedder = SentenceTransformerEmbedder(
                get_settings().embedding_model, get_settings().embedding_revision
            )
    return app.state.embedder


def app_graph(app: Any) -> GraphStore:
    """Neo4j when MEMORY_LAYER_GRAPH_ENABLED, otherwise a no-op. One driver per app."""
    with _building:
        if getattr(app.state, "graph", None) is None:
            settings = get_settings()
            app.state.graph = graph_from_settings(settings) if settings.graph_enabled else NoGraph()
    return app.state.graph


def app_memory_writer(app: Any, embedder: Embedder, graph: GraphStore) -> MemoryWriter:
    """The writer, one per app. Without an LLM it still takes facts a caller extracted."""
    with _building:
        if getattr(app.state, "memory_writer", None) is None:
            settings = get_settings()
            try:
                llm = build_llm(settings)
            except LLMNotConfigured as exc:
                llm = UnconfiguredLLM(str(exc))
            app.state.memory_writer = MemoryWriter(
                llm,
                embedder,
                settings,
                extract_version=settings.extract_version,
                graph=graph,
            )
    return app.state.memory_writer


def get_embedder(request: Request) -> Embedder:
    return app_embedder(request.app)


def get_graph(request: Request) -> GraphStore:
    return app_graph(request.app)


def get_memory_writer(
    request: Request,
    embedder: Annotated[Embedder, Depends(get_embedder)],
    graph: Annotated[GraphStore, Depends(get_graph)],
) -> MemoryWriter:
    return app_memory_writer(request.app, embedder, graph)


def get_extracting_writer(
    writer: Annotated[MemoryWriter, Depends(get_memory_writer)],
) -> MemoryWriter:
    """The writer for a step that always uses the LLM: 503 up front without one."""
    return require_llm(writer)


def require_llm(writer: MemoryWriter) -> MemoryWriter:
    if writer.llm_missing:
        raise HTTPException(503, writer.llm_missing)
    return writer


def get_reranker(request: Request) -> Reranker | None:
    """The cross-encoder when MEMORY_LAYER_RERANK_MODEL is set. One per app, so the model
    loads once."""
    with _building:
        if not hasattr(request.app.state, "reranker"):
            request.app.state.reranker = reranker_from_settings(get_settings())
    return request.app.state.reranker


def get_memory_searcher(
    request: Request,
    embedder: Annotated[Embedder, Depends(get_embedder)],
    graph: Annotated[GraphStore, Depends(get_graph)],
    reranker: Annotated[Reranker | None, Depends(get_reranker)],
) -> MemorySearcher:
    with _building:
        if getattr(request.app.state, "access_log", None) is None:
            request.app.state.access_log = new_access_log()
    return MemorySearcher(
        embedder, graph, get_settings(), reranker, access_log=request.app.state.access_log
    )


# --- Endpoints ------------------------------------------------------------------------


def authorized_add_scope(body: AddRequest, caller: Caller) -> Scope:
    """The write's scope, once the key is allowed it. A dependency so it runs before
    the LLM client is built: an unauthorised key gets 403, not a hint about config."""
    scope = body.scope()
    caller.require_user(scope.user_id)
    return scope


def stable_message_id(scope: Scope, index: int, message: MessageIn) -> str:
    """An id for a message sent without one: the same for the same message in the same
    place, so a retried add is recognised (nothing stored twice, no confidence raised by
    a fact "said again"). Send your own ids when the same words at the same position of
    two different adds are two different messages."""
    key = json.dumps(
        [
            scope.user_id,
            scope.agent_id,
            scope.session_id,
            index,
            message.role,
            message.content,
            message.timestamp,
        ]
    )
    return f"msg-{hashlib.sha256(key.encode()).hexdigest()[:16]}"


def trust_ceiling(request: Request, caller: Caller) -> Trust | None:
    """The highest trust this write may claim: the key's own ceiling (keys create
    --trust-ceiling), and MEMORY_LAYER_MCP_TRUST for calls made by the MCP tools (they mark
    themselves), whichever is lower. None: the caller's word is taken."""
    ceilings: list[Trust] = [caller.trust_ceiling] if caller.trust_ceiling else []
    if request.headers.get(VIA_HEADER) == VIA_MCP:
        ceilings.append(get_settings().mcp_trust)
    return min(ceilings, key=policy.rank) if ceilings else None


def capped_source(
    role: str, source: Literal["user", "agent", "external"] | None, ceiling: Trust | None
) -> Literal["user", "agent", "external"] | None:
    """A message's source, lowered to the ceiling when its role or source is higher."""
    if ceiling is None:
        return source
    trust = policy.trust_of(role, source)
    lowered = policy.capped(trust, ceiling)
    if lowered == trust:
        return source
    return "external" if lowered == "external" else "agent"


@router.post("/add", response_model=AddResult, responses={409: {}, 422: {}})
def add_memories(
    body: AddRequest,
    caller: LLMCaller,
    scope: Annotated[Scope, Depends(authorized_add_scope)],
    sessions: OnDemand,
    writer: Annotated[MemoryWriter, Depends(get_memory_writer)],
    ceiling: Annotated[Trust | None, Depends(trust_ceiling)],
    idempotency_key: Annotated[
        str | None,
        Header(
            min_length=1,
            max_length=200,
            description="Send the same key when retrying an add (after a timeout, say): "
            "if the first one finished, its answer is returned instead of extracting "
            "again (with Idempotent-Replayed: true); while it's still running, 409. "
            "Kept 24 hours, per API key. The same key with a different body is 422.",
        ),
    ] = None,
) -> Any:
    """Extract facts from the messages and reconcile them with what's already stored.
    Takes a pooled connection per database step, none while the LLM works."""
    if body.messages and not body.facts and writer.llm_missing:
        raise HTTPException(503, writer.llm_missing)  # before embedding anything
    if idempotency_key is None:
        return _add(body, caller, scope, sessions, writer, ceiling)
    request_hash = hashlib.sha256(
        (scope.model_dump_json() + body.model_dump_json()).encode()
    ).hexdigest()
    with sessions() as session, session.transaction():
        state, stored = session.idempotency.begin(
            caller.name,
            idempotency_key,
            user_id=scope.user_id,
            request_hash=request_hash,
            stale_seconds=IDEMPOTENT_STALE_SECONDS,
        )
    if state == "done":
        return JSONResponse(stored, headers={"Idempotent-Replayed": "true"})
    if state == "running":
        raise HTTPException(409, "an add with this Idempotency-Key is still running")
    if state == "mismatch":
        raise HTTPException(422, "this Idempotency-Key was used for a different add")
    try:
        result = _add(body, caller, scope, sessions, writer, ceiling)
    except BaseException:
        with sessions() as session, session.transaction():
            session.idempotency.abandon(caller.name, idempotency_key)
        raise
    with sessions() as session, session.transaction():
        session.idempotency.finish(caller.name, idempotency_key, result.model_dump(mode="json"))
    return result


# An add with an Idempotency-Key still "running" after this long died with its process:
# a retry runs it again. Longer than any add can run (MEMORY_LAYER_LLM_REQUEST_BUDGET_SECONDS).
IDEMPOTENT_STALE_SECONDS = 900.0


def _add(
    body: AddRequest,
    caller: Principal,
    scope: Scope,
    sessions: Sessions,
    writer: MemoryWriter,
    ceiling: Trust | None,
) -> AddResult:
    if body.facts is not None:
        facts = body.tagged_facts()
        if ceiling is not None:
            facts = [
                fact.model_copy(update={"trust": policy.capped(fact.trust, ceiling)})
                for fact in facts
            ]
        try:
            return writer.add_facts(sessions, facts, scope, actor=caller.actor())
        except LLMError as exc:
            raise HTTPException(llm_status(exc), str(exc)) from exc
    messages = [
        Message(
            id=m.id or stable_message_id(scope, index, m),
            role=m.role,
            content=m.content,
            timestamp=m.timestamp,
            source=capped_source(m.role, m.source, ceiling),
        )
        for index, m in enumerate(body.messages or [])  # the validator ensures one
    ]
    try:
        return writer.add(
            sessions,
            messages,
            scope,
            actor=caller.actor(),
            observed_at=body.observed_at,
            metadata={PROJECT_KEY: body.project} if body.project else None,
        )
    except LLMError as exc:
        raise HTTPException(llm_status(exc), str(exc)) from exc


@router.post("/search")
def search_memories(
    body: SearchRequest,
    request: Request,
    caller: Caller,
    sessions: OnDemand,
    searcher: Annotated[MemorySearcher, Depends(get_memory_searcher)],
) -> SearchResult:
    """Rank memories for a query (each hit carries its score breakdown), or, without a
    query, list them by filters only."""
    spec = _limited(body.spec(), caller)
    _charge_reranking(request, caller, searcher, [spec])
    # On demand: no connection is held while the query is embedded and ranked.
    return searcher.batch(sessions, {"result": spec}, actor=caller.actor())["result"]


@router.post("/batch-search")
def batch_search_memories(
    body: BatchSearchRequest,
    request: Request,
    caller: Caller,
    sessions: OnDemand,
    searcher: Annotated[MemorySearcher, Depends(get_memory_searcher)],
) -> BatchSearchResult:
    """Several named searches or listings in one round trip, e.g. everything an agent
    wants when a conversation starts. All query texts are embedded in one call."""
    specs = {query.name: _limited(query.spec(), caller) for query in body.queries}
    _charge_reranking(request, caller, searcher, specs.values())
    return BatchSearchResult(results=searcher.batch(sessions, specs, actor=caller.actor()))


# A request the reranker would score more pairs for than this counts against the
# per-key limit for expensive requests, as LLM calls do: one search with the defaults
# (30 memories and 30 turns) stays under it, a batch of several doesn't.
RERANK_PAIRS_CHARGED = 100


def _charge_reranking(
    request: Request, caller: Principal, searcher: MemorySearcher, specs: Iterable[SearchSpec]
) -> None:
    specs = list(specs)
    # A ranked search naming no user (only an agent or a session) ranks memories across
    # every user the key can reach (PERF-007): costly, like an LLM call.
    unscoped = any(spec.query and not spec.scope.user_id for spec in specs)
    if unscoped or searcher.rerank_pairs(specs) > RERANK_PAIRS_CHARGED:
        charge_expensive(request, caller)


def _limited(spec: SearchSpec, caller: Principal) -> SearchSpec:
    """An agent key that names a user must be allowed that user. One that names none
    (e.g. a sweep by agent_id) reads only the users its prefix covers. Categories the
    key may never read are added to the request's own exclusions. Quarantined facts
    are for reviewers: only admin keys may ask for them, so an agent that was talked
    into writing an instruction can't read it back (or release it)."""
    if spec.include_quarantined and caller.role != "admin":
        raise HTTPException(403, "include_quarantined needs an admin key")
    excluded = sorted(set(spec.exclude_sensitivity or ()) | caller.deny_sensitivity)
    return replace(
        spec,
        user_prefix=caller.read_limit(spec.scope.user_id),
        exclude_sensitivity=excluded or None,
    )


class MemoryForgetRequest(BaseModel):
    reason: str = Field(
        min_length=1,
        max_length=500,
        description="Why, for the audit log (e.g. a ticket number). It is kept forever, "
        "so don't put personal details in it.",
    )
    versions: Literal["all", "this"] = Field(
        default="all",
        description="all: the memory and every version of it. this: only this version, "
        "e.g. a corrected fact's old wording, keeping the current one.",
    )
    sources: bool = Field(
        default=True,
        description="Also erase the messages it was learned from, whole (anything else "
        "said in them goes too; facts learned from them stay).",
    )

    _no_nul = field_validator("reason", mode="after")(refuse_nul)


@router.post("/{memory_id}/forget", responses={404: {}})
def forget_one_memory(
    memory_id: UUID,
    body: MemoryForgetRequest,
    caller: Caller,
    session: DBSession,
    graph: Annotated[GraphStore, Depends(get_graph)],
) -> MemoryForgetReceipt:
    """Forget one memory, not the whole user: it and its versions become tombstones,
    with the observations drawn from them and (with sources) the messages they came
    from. Returns a receipt to keep, as forget does. Needs a key with erase access."""
    caller.require_memory(session, memory_id)
    try:
        receipt = forget_memory(
            session,
            memory_id,
            reason=body.reason,
            actor=caller.actor(),
            graph=graph,
            versions=body.versions,
            sources=body.sources,
        )
    except GraphError as exc:
        raise HTTPException(
            503, f"nothing was forgotten: the graph is unreachable ({exc})"
        ) from exc
    if receipt is None:
        raise HTTPException(404, "memory not found")
    return receipt


@router.post("/{memory_id}/confirm")
def confirm_memory(
    memory_id: UUID,
    caller: Caller,
    session: DBSession,
    graph: Annotated[GraphStore, Depends(get_graph)],
    body: ConfirmRequest | None = None,
) -> MemoryRecord:
    """The caller confirmed an unconfirmed fact (applies any change it was holding),
    released a quarantined one, or picked this side of a conflict (the other side is
    superseded)."""
    body = body or ConfirmRequest()
    caller.require_memory(session, memory_id)
    try:
        confirmation = gating.confirm(
            session,
            memory_id,
            actor=caller.actor(body.actor),
            source_message_id=body.source_message_id,
            source_excerpt=body.source_excerpt,
        )
    except gating.NotUnconfirmed as exc:
        raise _not_found_or(session, memory_id, 409, exc) from exc
    gating.sync_graph_after_confirm(graph, confirmation)
    return confirmation.memory


class ReleaseRequest(BaseModel):
    actor: str = Field(default="api", max_length=100, description="Who reviewed it.")


def admin_caller(caller: Caller) -> Principal:
    """Checked before the LLM client is built, so a non-admin key gets 403."""
    caller.require_admin()
    return caller


@router.post("/{memory_id}/release")
def release_memory(
    memory_id: UUID,
    caller: Annotated[Principal, Depends(admin_caller)],
    _llm_budget: LLMCaller,
    sessions: OnDemand,
    writer: Annotated[MemoryWriter, Depends(get_memory_writer)],
    graph: Annotated[GraphStore, Depends(get_graph)],
    body: ReleaseRequest | None = None,
) -> MemoryRecord:
    """Admin keys only: a person reviewed a quarantined fact and found it true. It is
    compared with current memories first (an LLM call), so it doesn't sit beside a
    memory it repeats or contradicts. Returns the memory now believed: the released
    fact, or, if it repeated one, that memory."""
    body = body or ReleaseRequest()
    try:
        confirmation = writer.release(sessions, memory_id, actor=caller.actor(body.actor))
    except gating.NotUnconfirmed as exc:
        with sessions() as session:
            raise _not_found_or(session, memory_id, 409, exc) from exc
    except LLMError as exc:
        raise HTTPException(llm_status(exc), str(exc)) from exc
    gating.sync_graph_after_confirm(graph, confirmation)
    return confirmation.memory


@router.post("/{memory_id}/reject")
def reject_memory(
    memory_id: UUID, caller: Caller, session: DBSession, body: RejectRequest | None = None
) -> MemoryRecord:
    """The caller says an unconfirmed fact was misheard. Kept for history only."""
    caller.require_memory(session, memory_id)
    try:
        return gating.reject(
            session, memory_id, actor=caller.actor((body or RejectRequest()).actor)
        )
    except gating.NotUnconfirmed as exc:
        raise _not_found_or(session, memory_id, 409, exc) from exc


def _not_found_or(session, memory_id: UUID, status: int, exc: Exception) -> HTTPException:
    if session.memories.get_memory(memory_id) is None:
        return HTTPException(404, "memory not found")
    return HTTPException(status, str(exc))


@router.patch("/{memory_id}")
def patch_memory(
    memory_id: UUID, body: PatchRequest, caller: Caller, session: DBSession
) -> MemoryRecord:
    """Change a memory's metadata or expiry (not its text: send a changed fact to add,
    so it's compared and versioned). Audited with the names of the changed keys."""
    if body.metadata is None and "expires_at" not in body.model_fields_set:
        raise HTTPException(422, "nothing to change: send metadata and/or expires_at")
    caller.require_memory(session, memory_id)
    try:
        return updates.patch(
            session,
            memory_id,
            actor=caller.actor(body.actor),
            metadata=body.metadata,
            set_expiry="expires_at" in body.model_fields_set,
            expires_at=body.expires_at,
            reason=body.reason,
        )
    except updates.NotPatchable as exc:
        raise HTTPException(404, str(exc)) from exc


@router.post("/{memory_id}/close")
def close_memory_item(
    memory_id: UUID, body: CloseRequest, caller: Caller, session: DBSession
) -> MemoryRecord:
    """Mark a commitment as done or a complaint as resolved."""
    try:
        caller.require_memory(session, memory_id)
        return close_item(session, memory_id, note=body.note, actor=caller.actor())
    except NotAnOpenItem as exc:
        raise _not_found_or(session, memory_id, 409, exc) from exc


@router.get("/{memory_id}/explain")
def explain_memory(memory_id: UUID, caller: Caller, session: DBSession) -> Explanation:
    """Where a memory came from, how it relates to other versions, why it last ranked."""
    caller.require_memory(session, memory_id)
    explanation = explain(session, memory_id, deny=caller.deny_sensitivity)
    if explanation is None:
        raise HTTPException(404, "memory not found")
    return explanation


@router.get("/{memory_id}/history")
def memory_history(
    memory_id: UUID,
    caller: Caller,
    session: DBSession,
    accesses: Annotated[
        int,
        Query(
            ge=0,
            le=MAX_ACCESSES,
            description="How many of the newest ACCESS entries (searches that returned "
            "the memory) to include. more_accesses says if there were older ones; each "
            "version's access_count has the total.",
        ),
    ] = DEFAULT_ACCESSES,
) -> History:
    """Every version of a memory, every audit entry that changed any of them, and the
    newest searches that returned them."""
    caller.require_memory(session, memory_id)
    result = history(session, memory_id, deny=caller.deny_sensitivity, accesses=accesses)
    if result is None:
        raise HTTPException(404, "memory not found")
    return result


def _and(*conditions: dict[str, Any] | None) -> dict[str, Any] | None:
    """Several `where` conditions that must all hold; None if there are none."""
    given = [c for c in conditions if c]
    if not given:
        return None
    return given[0] if len(given) == 1 else {"and": given}

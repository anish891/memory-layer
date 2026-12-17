"""Response types. They mirror the server's models but accept fields they don't know,
so a newer server doesn't break an older client. Ids are plain strings."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field

T = TypeVar("T")


class Page(list[T]):
    """A page of a list endpoint: a plain list, plus next_cursor (from the server's
    X-Next-Cursor header) to pass as cursor= for the next page; None at the end."""

    next_cursor: str | None = None


class _Model(BaseModel):
    model_config = ConfigDict(extra="allow")


# --- Memories -------------------------------------------------------------------------


class Memory(_Model):
    """One stored memory (a version of a belief about a user)."""

    id: str
    user_id: str | None = None
    agent_id: str | None = None
    session_id: str | None = None
    text: str | None = None  # None once forgotten
    entities: list[str] = Field(default_factory=list)
    confidence: float
    status: str  # active, conflicted, superseded, unconfirmed, rejected, forgotten
    version: int = 1
    previous_version_id: str | None = None
    valid_from: datetime | None = None
    valid_to: datetime | None = None
    created_at: datetime
    last_accessed_at: datetime | None = None
    access_count: int = 0
    forgotten_at: datetime | None = None
    kind: str = "fact"
    item_state: Literal["open", "closed"] | None = None
    due_date: date | None = None
    owed_by: str | None = None
    closed_at: datetime | None = None
    closed_note: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    expires_at: datetime | None = None
    trust: str = "user"  # user, agent, external, app or derived
    # Sensitive-data categories screening found: payment_card, aadhaar, pan, health.
    sensitivity: list[str] = Field(default_factory=list)


class MemoryChange(_Model):
    relation: Literal["NEW", "DUPLICATE", "REFINES", "CONTRADICTS"]
    kind: str = "fact"
    memory_id: str
    previous_memory_id: str | None = None
    status: str


class FailedFact(_Model):
    source_message_id: str
    error: str


class AddResult(_Model):
    changes: list[MemoryChange]
    facts_extracted: int
    facts_dropped: int
    # Facts whose comparison failed; the others were written. Send these again.
    failed: list[FailedFact] = []


# --- Search ---------------------------------------------------------------------------


class ScoreBreakdown(_Model):
    cosine: float
    recency: float
    confidence: float
    graph: float
    keyword: float = 0.0  # share of the query's words in the memory, rare words weigh more
    entity: float = 0.0  # share of the names in the query that the memory also names
    rerank: float = 0.0  # the server's cross-encoder score, when it has a rerank model
    score: float


class ScoreWeights(_Model):
    cosine: float
    recency: float
    confidence: float
    graph: float
    keyword: float = 0.0
    entity: float = 0.0
    rerank: float = 0.0


class SearchHit(_Model):
    rank: int
    memory: Memory
    breakdown: ScoreBreakdown | None = None  # None for a listing: nothing was scored


class Turn(_Model):
    """A stored conversation turn."""

    id: str
    user_id: str | None = None
    agent_id: str | None = None
    session_id: str | None = None
    message_id: str
    role: str
    content: str | None = None
    said_at: str | None = None
    created_at: datetime
    source: str = "user"
    sensitivity: list[str] = Field(default_factory=list)  # categories screening found


class TurnMemory(_Model):
    """A memory a conversation turn led to."""

    id: str
    status: str
    kind: str
    text: str


class ConversationTurn(Turn):
    memories: list[TurnMemory] = Field(default_factory=list)  # whose provenance cites it


class Conversation(_Model):
    """A user's conversation as kept: screened turns, oldest first, with their memories."""

    user_id: str
    turns: list[ConversationTurn]
    truncated: bool = False  # older turns were left out by the limit
    withheld: int = 0  # turns with a sensitive-data label this key may not read
    next_cursor: str | None = None  # pass as cursor= for older turns; None at the start


class TurnHit(_Model):
    rank: int
    turn: Turn
    similarity: float
    keyword: float = 0.0
    rerank: float = 0.0


class ChunkRecord(_Model):
    id: str
    document_id: str
    version_id: str
    version: int
    title: str | None = None
    heading: str | None = None
    text: str | None = None
    char_start: int
    char_end: int
    trust: str
    status: str
    sensitivity: list[str] = Field(default_factory=list)
    valid_from: datetime
    user_id: str | None = None


class ChunkHit(_Model):
    rank: int
    chunk: ChunkRecord
    breakdown: ScoreBreakdown


class SearchResult(_Model):
    hits: list[SearchHit]
    turns: list[TurnHit] = Field(default_factory=list)
    # Document chunks, only when asked for (chunks_k).
    chunks: list[ChunkHit] | None = None
    weights: ScoreWeights | None = None
    include_history: bool = False
    ranked: bool = True  # False for a listing without a query

    @property
    def memories(self) -> list[Memory]:
        """Just the memories, best first."""
        return [hit.memory for hit in self.hits]


# --- Explain and history --------------------------------------------------------------


class SourceDocument(_Model):
    """Where in a document a fact was learned."""

    document_id: str
    version_id: str
    version: int
    title: str | None = None
    chunk_id: str
    char_start: int
    char_end: int


class Source(_Model):
    source_message_id: str
    extra: dict[str, Any] = Field(default_factory=dict)
    source_excerpt: str | None = None
    extractor_model: str
    prompt_version: str
    relation: str | None = None
    relation_reason: str | None = None
    created_at: datetime
    document: SourceDocument | None = None  # set when the source is a document chunk


class RelatedMemory(_Model):
    id: str
    text: str | None = None
    status: str
    confidence: float
    relation: str | None = None


class Ranking(_Model):
    at: datetime
    audit_seq: int
    rank: int
    k: int
    breakdown: ScoreBreakdown


class Explanation(_Model):
    memory: Memory
    created_by: str | None = None
    sources: list[Source] = Field(default_factory=list)
    previous_version: RelatedMemory | None = None
    next_versions: list[RelatedMemory] = Field(default_factory=list)
    conflicts: list[RelatedMemory] = Field(default_factory=list)
    last_ranking: Ranking | None = None


class AuditEntry(_Model):
    seq: int
    action: str
    actor: str
    created_at: datetime
    prev_hash: str
    hash: str
    memory_id: str | None = None
    reason: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
    user_id: str | None = None


class History(_Model):
    memory_id: str
    versions: list[Memory]
    audit: list[AuditEntry]  # every change, and the newest ACCESS entries
    more_accesses: bool = False  # older ACCESS entries were left out


# --- Prefetch -------------------------------------------------------------------------


class PrefetchItem(_Model):
    id: str
    kind: str
    text: str
    status: str
    trust: str = "user"  # user, agent, external, app or derived
    item_state: str | None = None
    due_date: date | None = None
    owed_by: str | None = None
    created_at: datetime


class Prefetch(_Model):
    user_id: str
    open_commitments: list[PrefetchItem] = Field(default_factory=list)
    open_complaints: list[PrefetchItem] = Field(default_factory=list)
    to_confirm: list[PrefetchItem] = Field(default_factory=list)
    recent_facts: list[PrefetchItem] = Field(default_factory=list)
    took_ms: float = 0.0


# --- Forget and audit -----------------------------------------------------------------


class MemoryForgetReceipt(_Model):
    """Proof that one memory was forgotten: it, its versions, the observations drawn
    from them, and (with sources) the messages they came from. Keep it, as a
    ForgetReceipt."""

    kind: str = "memory"
    receipt_id: str
    user_id: str | None = None
    scope: dict[str, Any]
    memory_ids: list[str]
    turn_message_ids: list[str] = []
    turns_forgotten: int = 0
    reason: str
    forgotten_at: datetime
    audit_seq: int
    chain_head: str


class SessionForgetReceipt(_Model):
    """Proof that what a session stored with no user id was forgotten. Keep it."""

    kind: str = "session"
    receipt_id: str
    session_id: str
    agent_id: str | None = None
    memories_forgotten: int
    turns_forgotten: int = 0
    documents_forgotten: int = 0
    chunks_forgotten: int = 0
    connectors_disconnected: int = 0
    reason: str
    forgotten_at: datetime
    audit_seq: int
    chain_head: str


class ForgetReceipt(_Model):
    """Proof of an erasure. Keep it: pass it to verify_audit later to show the log
    still contains the erasure and nothing after it was cut off."""

    receipt_id: str
    user_id: str
    memories_forgotten: int
    turns_forgotten: int = 0
    documents_forgotten: int = 0
    chunks_forgotten: int = 0
    connectors_disconnected: int = 0
    graph_purged: bool
    reason: str
    forgotten_at: datetime
    audit_seq: int
    chain_head: str


class ChainBreak(_Model):
    seq: int
    reason: str


class AnchorCheck(_Model):
    seq: int
    found: bool
    matches: bool


class ChainReport(_Model):
    ok: bool
    entries_checked: int
    head_hash: str
    first_break: ChainBreak | None = None
    anchor: AnchorCheck | None = None
    # Set when the server reused a recent full check, plus what was added since.
    full_check_at: datetime | None = None


# --- Revert, profiles, reflection ------------------------------------------------------


class RevertReport(_Model):
    revert_id: str
    user_id: str
    dry_run: bool
    sources_matched: int
    reverted: list[str]  # memories no longer believed
    restored: list[str]  # earlier versions believed again
    kept: list[str]  # memories other sources still support
    turns_hidden: int
    reason: str
    audit_seq: int | None = None
    chain_head: str | None = None


class ImportRecord(_Model):
    """One version of one source imported about a user."""

    id: str
    user_id: str
    source_id: str
    kind: str
    version: str
    message_ids: list[str]
    facts_extracted: int
    imported_at: datetime
    reverted_at: datetime | None = None


class ImportResult(_Model):
    import_id: str
    status: Literal["imported", "unchanged", "nothing_new"]
    new_messages: int
    # Skipped: imported for this user before the user was forgotten.
    forgotten_messages: int = 0
    result: AddResult | None = None


class UserSummary(_Model):
    user_id: str
    memories: int  # current: active, unconfirmed, quarantined or conflicted
    pending: int  # of those, waiting for a confirm or reject
    last_activity: datetime


class UserList(_Model):
    users: list[UserSummary]
    truncated: bool = False
    next_cursor: str | None = None  # pass as cursor= for the next page; None at the end


class ProfileLine(_Model):
    text: str
    memory_ids: list[str]
    stale: bool = False  # a cited memory is no longer current
    sensitivity: list[str] = Field(default_factory=list)  # its memories' and its own


class Profile(_Model):
    user_id: str
    version: int
    lines: list[ProfileLine]
    model: str
    prompt_version: str
    memories_read: int
    created_at: datetime


class ReflectionResult(_Model):
    user_id: str
    memories_read: int
    proposed: int
    kept: int
    changes: list[MemoryChange]


# --- Health ---------------------------------------------------------------------------


class Health(_Model):
    status: str
    version: str
    graph_enabled: bool = False


class Readiness(_Model):
    status: str
    database: str


# --- Documents and connectors -------------------------------------------------------------


class IngestResult(_Model):
    document_id: str
    version_id: str
    version: int
    status: str  # added, new_version or unchanged
    chunks: int
    chunks_quarantined: int = 0
    facts: AddResult | None = None
    facts_flagged: int = 0
    facts_reverted: int = 0
    chunks_pending: int = 0


class DocumentSummary(_Model):
    id: str
    user_id: str | None = None
    agent_id: str | None = None
    session_id: str | None = None
    source_type: str
    external_id: str | None = None
    title: str | None = None
    trust: str
    status: str
    created_at: datetime
    updated_at: datetime
    expires_at: datetime | None = None
    version_id: str | None = None
    version: int | None = None
    mime_type: str | None = None
    byte_size: int | None = None
    chunks: int = 0
    chunks_quarantined: int = 0
    facts_learned: int = 0


class DocumentVersion(_Model):
    id: str
    version: int
    status: str
    mime_type: str | None = None
    byte_size: int | None = None
    extractor: str
    created_at: datetime
    facts_learned: int = 0


class ChunkSpan(_Model):
    id: str
    version_id: str
    ordinal: int
    char_start: int
    char_end: int
    status: str


class Job(_Model):
    """A background job: a document or import sent with ?wait=false, or a hook save."""

    id: str
    kind: str  # document, import or add
    status: str  # queued, running, done, failed or cancelled
    user_id: str | None = None
    attempts: int = 0
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    result: dict[str, Any] | None = None  # what the request would have returned
    error: str | None = None


class DocumentDetail(_Model):
    id: str
    source_type: str
    title: str | None = None
    trust: str
    status: str
    versions: list[DocumentVersion]
    chunks: list[ChunkSpan]  # ids and offsets, never the text
    audit: list[AuditEntry] = Field(default_factory=list)


class DeleteReceipt(_Model):
    """What deleting a document undid. Keep it: audit_seq and chain_head are an anchor
    for verify_audit."""

    document_id: str
    revert_id: str
    dry_run: bool
    chunks_removed: int
    memories_reverted: list[str]
    memories_restored: list[str]
    memories_kept: list[str]
    audit_seq: int | None = None
    chain_head: str | None = None


class Connector(_Model):
    """An outside program that pushes documents. The server keeps no credentials."""

    id: str
    type: str
    name: str
    user_id: str | None = None
    agent_id: str | None = None
    session_id: str | None = None
    status: str  # active, paused or disconnected
    created_by: str
    created_at: datetime
    last_sync_at: datetime | None = None
    last_sync: dict[str, Any] | None = None
    documents: dict[str, int] = Field(default_factory=dict)


class ConnectorReceipt(_Model):
    """What disconnecting a connector did. Keep it: pass audit_seq and chain_head to
    verify_audit to show the log still holds it."""

    receipt_id: str
    connector_id: str
    forget: bool
    dry_run: bool
    reason: str
    documents_forgotten: int = 0
    chunks_forgotten: int = 0
    memories_reverted: list[str] = Field(default_factory=list)
    memories_forgotten: list[str] = Field(default_factory=list)
    memories_restored: list[str] = Field(default_factory=list)
    memories_kept: list[str] = Field(default_factory=list)
    disconnected_at: datetime
    audit_seq: int | None = None
    chain_head: str | None = None

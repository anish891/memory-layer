import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from enum import StrEnum
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import (
    AfterValidator,
    BaseModel,
    Field,
    SerializerFunctionWrapHandler,
    StringConstraints,
    field_validator,
    model_serializer,
    model_validator,
)


def assume_utc(value: datetime | None) -> datetime | None:
    """One rule for times without an offset: they are UTC (BE-012). Postgres would
    otherwise read them in its session's zone, while message timestamps were already
    taken as UTC."""
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


# Every datetime the API accepts: an offset is kept, none means UTC.
UtcDatetime = Annotated[datetime, AfterValidator(assume_utc)]


class Scope(BaseModel):
    """Who a memory belongs to. Any combination, but at least one."""

    user_id: str | None = None
    agent_id: str | None = None
    session_id: str | None = None

    @model_validator(mode="after")
    def _at_least_one(self) -> "Scope":
        if not (self.user_id or self.agent_id or self.session_id):
            raise ValueError("scope needs at least one of user_id, agent_id, session_id")
        return self

    def as_filters(self) -> dict[str, str]:
        return {key: value for key, value in self.model_dump().items() if value is not None}


class Message(BaseModel):
    id: str
    role: str  # "user", "assistant", or a speaker's name
    content: str
    timestamp: str | None = None  # free-form; lets extraction resolve "yesterday"
    # Where the text came from, when the role doesn't say: "user", "agent", or
    # "external" (tool output, a document). Sets the facts' trust; see policy.py.
    source: Literal["user", "agent", "external"] | None = None


# --- What the LLM returns -------------------------------------------------------------


# Free text, so applications can bring their own vocabulary. memory_layer's own
# extraction uses "fact", "commitment" and "complaint".
MemoryKind = Annotated[str, StringConstraints(min_length=1, max_length=40)]

# Kinds that get an open/closed lifecycle (item_state) when written.
LIFECYCLE_KINDS = frozenset({"commitment", "complaint", "issue"})


class ExtractedFact(BaseModel):
    text: str = Field(description="One self-contained fact, in the third person.")
    entities: list[str] = Field(default_factory=list)
    confidence: float = Field(ge=0.0, le=1.0)
    source_message_id: str = Field(description="id of the message the fact came from")
    kind: MemoryKind = "fact"
    owed_by: str | None = Field(
        default=None, description="Commitments only: who has to act (user, agent, a name)."
    )
    due_date: date | None = Field(default=None, description="Commitments only: YYYY-MM-DD.")


class Extraction(BaseModel):
    facts: list[ExtractedFact]


class ExtractedFactV7(ExtractedFact):
    valid_until: date | None = Field(
        default=None,
        description="Only for facts that are true for a while (a trip, a short-term "
        "plan): the last date it holds, YYYY-MM-DD. Empty for anything lasting, and "
        "for events that happened.",
    )


class ExtractionV7(BaseModel):
    """extract-v7's output: facts can say when they stop being true."""

    facts: list[ExtractedFactV7]


class Relation(StrEnum):
    NEW = "NEW"
    DUPLICATE = "DUPLICATE"
    REFINES = "REFINES"
    CONTRADICTS = "CONTRADICTS"


# Metadata is kept with every version of a memory, so it is capped: ids, tags and
# small values, not documents.
MAX_METADATA_BYTES = 64_000


def check_metadata_size(value: dict[str, Any] | None) -> dict[str, Any] | None:
    if value is not None and len(json.dumps(value, default=str)) > MAX_METADATA_BYTES:
        raise ValueError(f"over {MAX_METADATA_BYTES} bytes as JSON")
    return value


def refuse_nul(value: Any) -> Any:
    """Postgres text can't hold NUL characters. Refused up front, so a request that
    would fail at the database is turned away before any LLM work is spent on it."""
    if isinstance(value, str) and "\x00" in value:
        raise ValueError("text may not contain NUL characters")
    if isinstance(value, list):
        for item in value:
            refuse_nul(item)
    return value


class ClientFact(BaseModel):
    """A fact the application extracted itself. It skips memory_layer's extraction but
    still goes through comparison with existing memories (duplicate, refines,
    contradicts), so reconciliation happens here as usual."""

    text: str = Field(min_length=1, max_length=4000)
    kind: MemoryKind = "fact"
    metadata: dict[str, Any] = Field(default_factory=dict)
    status: Literal["active", "unconfirmed"] = "active"
    confidence: float = Field(ge=0.0, le=1.0)
    expires_at: UtcDatetime | None = None
    entities: list[str] = Field(default_factory=list)
    source_message_id: str = Field(min_length=1)
    source_excerpt: str | None = Field(
        default=None, max_length=2000, description="What was said; kept in provenance."
    )
    extra: dict[str, Any] = Field(
        default_factory=dict,
        description="Kept with this source's provenance, e.g. your own ids or scores. "
        "Purged on forget.",
    )
    trust: Literal["user", "agent", "external", "app"] = Field(
        default="app",
        description="Where the fact came from: 'app' (your own extraction, the default), "
        "or the original source if you know it. 'external' facts are held unconfirmed.",
    )
    reconcile: bool = Field(
        default=True,
        description="false stores the fact as NEW without comparing it to other "
        "memories, and later facts aren't compared to it: for records that must stand "
        "on their own, such as a summary of each call. Still screened by the write "
        "policy and audited.",
    )
    on_contradiction: Literal["confidence", "replace"] = Field(
        default="confidence",
        description="What happens if this fact contradicts a stored one. 'confidence' "
        "(default): the newer fact wins unless the two confidences are within the "
        "conflict margin, which marks both conflicted. 'replace': the newer fact wins "
        "outright, e.g. for something the person stated plainly. The old version stays "
        "in history. An unconfirmed fact is still only held until confirmed.",
    )

    _no_nul = field_validator(
        "text", "kind", "entities", "source_message_id", "source_excerpt", mode="after"
    )(refuse_nul)
    _small_metadata = field_validator("metadata", "extra", mode="after")(check_metadata_size)


class Classification(BaseModel):
    relation: Relation
    target_memory_id: UUID | None = Field(
        default=None, description="The existing memory involved. Required unless NEW."
    )
    reason: str = Field(description="One sentence on why.")


class ClassificationV3(Classification):
    """classify-v3's output: a contradiction can be marked as an update."""

    update: bool = Field(
        default=False,
        description="CONTRADICTS only: true if the new fact is a change since the "
        "existing memory was true, or explicitly corrects it.",
    )


# --- Stored memories ------------------------------------------------------------------


class MemoryRecord(BaseModel):
    """A row of the memories table, minus the embedding."""

    @property
    def scope(self) -> Scope:
        return Scope(user_id=self.user_id, agent_id=self.agent_id, session_id=self.session_id)

    id: UUID
    user_id: str | None
    agent_id: str | None
    session_id: str | None
    text: str | None  # None once forgotten
    entities: list[str]
    confidence: float
    status: str
    version: int
    previous_version_id: UUID | None
    valid_from: datetime
    valid_to: datetime | None
    created_at: datetime
    last_accessed_at: datetime | None
    access_count: int
    forgotten_at: datetime | None
    kind: MemoryKind
    item_state: Literal["open", "closed"] | None  # None for facts
    due_date: date | None
    owed_by: str | None
    closed_at: datetime | None
    closed_note: str | None
    metadata: dict[str, Any]
    expires_at: datetime | None
    trust: str = "user"  # user, agent, external, app or derived; see policy.py
    # Sensitive-data categories found by screening (memory/sensitive.py).
    sensitivity: list[str] = Field(default_factory=list)
    # Set when the only document version it came from was replaced by one that no
    # longer says it: still believed, waiting for a confirm or reject.
    source_changed_at: datetime | None = None

    @model_serializer(mode="wrap")
    def _leave_out_unset_flag(self, handler: SerializerFunctionWrapHandler) -> Any:
        """Only a flagged memory carries source_changed_at, so every other memory looks
        exactly as it did before documents existed."""
        data = handler(self)
        if isinstance(data, dict) and self.source_changed_at is None:
            data.pop("source_changed_at", None)
        return data


class SourceDocument(BaseModel):
    """Where in a document a fact was learned: the chunk its provenance cites."""

    document_id: UUID
    version_id: UUID
    version: int
    title: str | None  # None once the document is forgotten
    chunk_id: UUID
    char_start: int
    char_end: int


class Source(BaseModel):
    """One provenance row: a message that led to this memory, and what was decided."""

    source_message_id: str
    extra: dict[str, Any] = Field(default_factory=dict)
    source_excerpt: str | None
    extractor_model: str
    prompt_version: str
    relation: str | None  # a Relation, or CONFIRMS for the message that confirmed it
    relation_reason: str | None
    created_at: datetime
    document: SourceDocument | None = None  # set when the source is a document chunk


def window_open(memory: MemoryRecord) -> bool:
    """Still within its validity window: no end, or (a temporary fact) an end ahead."""
    return memory.valid_to is None or memory.valid_to > datetime.now(UTC)


class TurnRecord(BaseModel):
    id: UUID
    user_id: str | None
    agent_id: str | None
    session_id: str | None
    message_id: str
    role: str
    content: str | None
    said_at: str | None
    created_at: datetime
    source: str = "user"  # user, agent, external or app: the message's trust tier
    sensitivity: list[str] = []  # sensitive-data categories in the message (sensitive.py)


# --- Projects ---------------------------------------------------------------------------

# Metadata key naming the project (e.g. a git repository) a memory was learned in. A
# memory without it belongs to no project and is seen everywhere.
PROJECT_KEY = "project"


def project_condition(project: str | None) -> dict[str, Any] | None:
    """A `where` for one project's memories plus those in no project; None (no limit)
    when no project is named."""
    if project is None:
        return None
    return {"or": [{PROJECT_KEY: {"eq": project}}, {PROJECT_KEY: {"exists": False}}]}


def project_of(metadata: dict[str, Any] | None) -> str | None:
    value = (metadata or {}).get(PROJECT_KEY)
    return value if isinstance(value, str) and value else None


# --- What a search or listing asks storage for -----------------------------------------


@dataclass(frozen=True)
class MemoryFilter:
    """Which memories a search or listing may return, shared by both so they agree.

    By default only what is believed now: active, conflicted or unconfirmed, inside its
    validity window and not expired. include_history adds superseded and rejected
    versions. Quarantined ones appear only with include_quarantined; forgotten ones
    never. Turns use scope, user_prefix, as_of and the sensitivity filters.
    """

    scope: Scope
    include_history: bool = False
    include_unconfirmed: bool = True
    kinds: list[str] | None = None
    metadata: dict[str, Any] | None = None  # JSON containment: metadata @> this
    conditions: dict[str, Any] | None = None  # the API's `where` (memory/filters.py)
    open_items_only: bool = False
    # Only users whose id starts with this, for an agent key reading across its users.
    user_prefix: str | None = None
    include_quarantined: bool = False  # facts the write policy held back
    trust: Sequence[str] | None = None  # only these trust tiers
    # What memory_layer believed at this moment: memories recorded by then whose
    # validity window covered it, including versions superseded since.
    as_of: datetime | None = None
    # What was true at this moment, by when facts were said, whenever they were
    # recorded: for imported history. Unlike as_of, ignores created_at.
    valid_at: datetime | None = None
    # Only memories new facts may be compared with (not ones stored with reconcile false).
    reconcilable_only: bool = False
    # Sensitive-data labels (memory/sensitive.py): only memories with any of these, or
    # none with any of these.
    sensitivity: Sequence[str] | None = None
    exclude_sensitivity: Sequence[str] | None = None


ListOrder = Literal["created_at", "due_at"]


@dataclass(frozen=True)
class ChunkFilter:
    """Which document chunks a search may return. Only these filters apply to chunks:
    kinds, metadata, where, open items, include_history and valid_at are about memories.

    Now: active chunks (quarantined too with include_quarantined) whose window is open
    and that haven't expired. With as_of: chunks recorded by then whose window covered
    that moment, including versions replaced since; quarantined, reverted and forgotten
    ones never.
    """

    scope: Scope
    user_prefix: str | None = None
    include_quarantined: bool = False
    trust: Sequence[str] | None = None
    as_of: datetime | None = None
    sensitivity: Sequence[str] | None = None
    exclude_sensitivity: Sequence[str] | None = None


class ChunkRecord(BaseModel):
    """A document chunk as search returns it, with where it sits in its document."""

    id: UUID
    document_id: UUID
    version_id: UUID
    version: int
    title: str | None
    heading: str | None
    text: str | None
    char_start: int
    char_end: int
    trust: str
    status: str
    sensitivity: list[str] = Field(default_factory=list)
    valid_from: datetime
    user_id: str | None = None


@dataclass(frozen=True)
class ScoredChunk:
    """A chunk search may rank, with its raw signals (each 0..1)."""

    chunk: ChunkRecord
    similarity: float
    keyword: float


@dataclass(frozen=True)
class QueryTerms:
    """What keyword and entity matching look for in one query, each term weighted by
    how rare it is in the scope (BM25's idf), so a name that appears in one memory
    counts for more than a word that appears in all of them."""

    words: dict[str, float]  # stemmed lexeme -> weight
    entities: dict[str, float]  # lower-cased entity name -> weight
    rare_words: list[str]  # few enough matches to look them all up as candidates
    rare_entities: list[str]


@dataclass(frozen=True)
class ScoredCandidate:
    """A memory search may rank, with its raw signals (each 0..1)."""

    memory: MemoryRecord
    similarity: float
    keyword: float
    entity: float


# --- What the write path works with and returns ---------------------------------------


class Candidate(BaseModel):
    """An existing memory close enough to a new fact to be compared with it."""

    id: UUID
    status: str = "active"
    kind: str = "fact"
    text: str
    confidence: float
    version: int
    similarity: float
    valid_from: datetime | None = None


class MemoryChange(BaseModel):
    relation: Relation
    kind: MemoryKind = "fact"
    memory_id: UUID = Field(description="The memory that now holds the fact.")
    previous_memory_id: UUID | None = None
    status: str


class FailedFact(BaseModel):
    """A fact that was extracted but not written: comparing it with stored memories
    failed (the LLM was unreachable or answered badly). Send its message again."""

    source_message_id: str
    error: str


class AddResult(BaseModel):
    changes: list[MemoryChange]
    facts_extracted: int
    facts_dropped: int
    # Facts written before a failure stay written; these are the ones that weren't.
    failed: list[FailedFact] = Field(default_factory=list)


# --- Profiles and reflection (LLM output schemas) ---------------------------------------


class ProfileLine(BaseModel):
    text: str = Field(min_length=1, max_length=300)
    memory_ids: list[UUID] = Field(description="The memories this line is based on.")


class ProfileDraft(BaseModel):
    lines: list[ProfileLine]


class Observation(BaseModel):
    text: str = Field(min_length=1, max_length=300, description="One observation, third person.")
    confidence: float = Field(ge=0.0, le=1.0)
    memory_ids: list[UUID] = Field(description="At least two memories it follows from.")


class Reflection(BaseModel):
    observations: list[Observation]

"""What memory_layer needs from a database, without saying which database.

A Storage hands out Sessions. A Session is one unit of work on one connection: its
repositories read and write, and transaction() makes a block of their writes commit or
roll back together (an audit entry always commits with the change it describes).
Postgres is the implementation today (memory_layer.storage.postgres); an in-process
SQLite one is planned for embedded mode.

Everything memory_layer stores goes through these interfaces: only
memory_layer.storage.postgres knows it is Postgres.
"""

from collections.abc import Collection, Generator, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Literal, Protocol
from uuid import UUID

import numpy as np

from memory_layer.audit.chain import AuditEntry, NewEntry
from memory_layer.memory.models import (
    Candidate,
    ChunkFilter,
    ListOrder,
    MemoryFilter,
    MemoryRecord,
    QueryTerms,
    Relation,
    Scope,
    ScoredCandidate,
    ScoredChunk,
    Source,
    TurnRecord,
    project_condition,
)


class AuditRepo(Protocol):
    """The append-only, hash-chained audit_log. Entries are sealed by audit.chain, so
    every backend hashes them identically; the repository stores and reads them."""

    def append(self, new: list[NewEntry]) -> list[AuditEntry]:
        """Seal and store entries after the current head, as one batch, with writers
        serialised so two can't chain onto the same head. Commits with the caller's
        transaction if one is open."""
        ...

    def iter_entries(self, *, from_seq: int = 1, batch_size: int = 1000) -> Generator[AuditEntry]:
        """Stream the log from from_seq on, in seq order, without loading it all.
        Close the iterator if you stop early."""
        ...

    def entries_for(
        self, memory_ids: list[UUID], *, accesses: int | None = None
    ) -> tuple[list[AuditEntry], bool]:
        """Entries about these memories, oldest first: every change, and of the ACCESS
        entries (searches that returned them) only the newest `accesses` (None: all).
        Also says whether older ACCESS entries were left out."""
        ...

    def latest_ranking(self, memory_id: UUID) -> AuditEntry | None:
        """The most recent time search returned this memory (an ACCESS with a score)."""
        ...

    def entries_for_document(self, document_id: UUID) -> list[AuditEntry]:
        """Entries whose payload names this document, oldest first."""
        ...

    def entries_for_user(
        self,
        user_id: str,
        *,
        action: str | None = None,
        limit: int = 100,
        after_seq: int | None = None,
        exclude_action: str | None = None,
        before_seq: int | None = None,
    ) -> list[AuditEntry]:
        """Newest first: what the log records about one user, optionally one action
        (or all but one) and only entries after a seq."""
        ...

    def head(self) -> tuple[int, str]:
        """The last entry's seq and hash ((0, the genesis hash) for an empty log)."""
        ...

    def forgotten_after(self, user_id: str, seq: int) -> bool:
        """Whether a forget of this user was logged after seq."""
        ...

    def entry_at(self, seq: int) -> AuditEntry | None:
        """The entry with this seq, or None past the head."""
        ...

    def forget_summaries(self, *, after_seq: int = 0) -> list[AuditEntry]:
        """Every forget's summary entry (the one its receipt quotes) after a seq,
        oldest first."""
        ...

    def memory_forget_summaries(self, *, after_seq: int = 0) -> list[AuditEntry]:
        """The same for forgets of one memory (MEMORY_FORGET)."""
        ...

    def session_forget_summaries(self, *, after_seq: int = 0) -> list[AuditEntry]:
        """The same for forgets of a session's anonymous rows (SESSION_FORGET)."""
        ...


class MemoryRepo(Protocol):
    """The memories table and its provenance rows. Scoring and every decision stay
    in memory/; this reads, writes and locks rows. Locks last until the enclosing
    transaction ends."""

    def nearest(
        self,
        embedding: np.ndarray,
        which: MemoryFilter,
        limit: int,
    ) -> list[tuple[MemoryRecord, float]]:
        """Memories passing the filter, closest to the embedding first, with cosine
        similarity. Exact, not approximate, within the filter's scope: an approximate
        index filtered afterwards can silently miss a user's memories, which means
        missed duplicates and contradictions."""
        ...

    def query_terms(self, query: str, which: MemoryFilter, rare_limit: int = 100) -> QueryTerms:
        """The query's words (stemmed, stop words dropped) and the entities it names that
        memories in the scope also name, weighted with scoring.idf over that scope. Terms
        no memory contains are left out: they can't match, so they'd only shrink every
        score. rare_* lists the terms in at most rare_limit memories."""
        ...

    def hybrid_candidates(
        self,
        embedding: np.ndarray,
        terms: QueryTerms,
        which: MemoryFilter,
        limit: int,
    ) -> list[ScoredCandidate]:
        """The `limit` memories closest by embedding (exact, as in nearest), plus every
        memory containing one of the query's rare words or entities, each with three
        signals: cosine similarity; keyword, the idf-weighted share of terms.words it
        contains; entity, the same for terms.entities. Best similarity first."""
        ...

    def listing(self, which: MemoryFilter, limit: int, order_by: ListOrder) -> list[MemoryRecord]:
        """Memories passing the filter without any query text, e.g. "open commitments"."""
        ...

    def get_memory(self, memory_id: UUID) -> MemoryRecord | None: ...

    def version_chain(self, memory_id: UUID) -> list[MemoryRecord]:
        """Every version linked to this memory, oldest first: back through
        previous_version_id and forward through the versions that replaced it."""
        ...

    def next_versions(self, memory_id: UUID) -> list[MemoryRecord]: ...

    def touch(self, memory_ids: list[UUID]) -> None:
        """Record that memories were retrieved; feeds the recency signal."""
        ...

    def sources_for(self, memory_id: UUID) -> list[Source]: ...

    def insert_memory(
        self,
        *,
        scope: Scope,
        text: str,
        entities: list[str],
        embedding: np.ndarray,
        confidence: float,
        status: str = "active",
        version: int = 1,
        previous_version_id: UUID | None = None,
        kind: str = "fact",
        owed_by: str | None = None,
        due_date: date | None = None,
        metadata: dict | None = None,
        expires_at: datetime | None = None,
        trust: str = "user",
        valid_to: datetime | None = None,
        reconcile: bool = True,
        sensitivity: Collection[str] = (),
        valid_from: datetime | None = None,
    ) -> UUID:
        """valid_from: when the fact became known to be true (when its source was said);
        now if None. valid_to: when a temporary fact stops being true."""
        ...

    def close_item(self, memory_id: UUID, note: str | None) -> bool:
        """Close an open commitment or complaint. False if it isn't one, or is closed."""
        ...

    def close_memory(self, memory_id: UUID, status: str, at: datetime | None = None) -> None:
        """End a memory's validity window, at `at` (when what replaced it was said) or now.
        The row itself is kept for history. A window already closed keeps its end: the
        older side of a conflict stopped being believed when the contradiction arrived, not
        when the conflict was settled. A temporary fact whose end is still ahead is cut
        short (least() ignores a NULL valid_to). It never ends before it began."""
        ...

    def extend_valid_from(self, memory_id: UUID, said_at: datetime) -> None:
        """An earlier source said the same thing: the fact was already true then. Only for
        a first version, whose start no earlier version's end has to match."""
        ...

    def lock_memories(self, memory_ids: list[UUID]) -> None:
        """Lock rows for the rest of the transaction, always in id order, so two writers
        locking the same pair can't deadlock."""
        ...

    def lock_if_unchanged(self, memory_id: UUID, status: str) -> bool:
        """Lock a memory for the rest of the transaction if it still has this status and is
        still current. False if another write changed it since it was read."""
        ...

    def has_source(self, memory_id: UUID, source_message_id: str) -> bool: ...

    def reinforce(self, memory_id: UUID, confidence: float) -> None: ...

    def insert_provenance(
        self,
        *,
        memory_id: UUID,
        source_message_id: str,
        source_excerpt: str | None,
        extractor_model: str,
        prompt_version: str,
        relation: str,
        relation_reason: str | None,
        extra: dict | None = None,
        trust: str | None = None,
        chunk_id: UUID | None = None,
    ) -> None: ...

    def created_by(self, memory_ids: list[UUID]) -> dict[UUID, Relation | None]:
        """How each memory came to exist: the relation on its first provenance row. A
        confirmation is evidence about a memory, not how it was created, so it's skipped.
        (The first row is always the creating one; DERIVED rows come after it.)"""
        ...

    def forget_user_memories(self, user_id: str) -> list[UUID]:
        """Turn every remaining memory of a user into a tombstone. Returns their ids."""
        ...

    def forget_memories(self, memory_ids: list[UUID]) -> list[UUID]:
        """Tombstone these memories, as forget does (text, entities, embedding and the
        rest erased; ids, times and links kept); the ids newly forgotten."""
        ...

    def purge_chunk_excerpts(self, document_ids: list[UUID]) -> int:
        """Erase the excerpts, reasons and extras of provenance rows citing these
        documents' chunks (the rows stay); how many rows changed."""
        ...

    def unowned_in_session(self, session_id: str, agent_id: str | None) -> list[UUID]:
        """The session's memories stored with no user id (and this agent's, if given),
        not yet forgotten."""
        ...

    def derived_from(self, memory_ids: list[UUID]) -> list[UUID]:
        """Observations (reflection) that cite any of these memories, not yet forgotten."""
        ...

    def source_messages(self, memory_ids: list[UUID]) -> list[str]:
        """The message (turn) ids these memories were learned from."""
        ...

    def purge_provenance(self, memory_ids: list[UUID]) -> None:
        """Drop the quoted text and the classifier's reasons; keep which message it was."""
        ...

    def mark_confirmed(self, memory_id: UUID, *, was: str = "unconfirmed") -> bool:
        """unconfirmed (or, when releasing, quarantined) -> active. False if it wasn't."""
        ...

    def embedding_of(self, memory_id: UUID) -> np.ndarray | None: ...

    def become_version_of(
        self,
        memory_id: UUID,
        previous: UUID,
        version: int,
        relation: str,
        reason: str,
    ) -> None:
        """A released quarantined fact turned out to change an existing memory: link it as
        that memory's next version, and record on its creating provenance row how it came
        to be, so a later revert of its source brings the earlier version back."""
        ...

    def conflict_partner(self, memory: MemoryRecord) -> UUID | None:
        """The other side of a live conflict. A contradiction leaves the newer memory
        current and the older one closed, both conflicted; anything else means the
        conflict is over (or this memory was never in one)."""
        ...

    def reopen_memory(self, memory_id: UUID) -> None:
        """Make a memory current again: active, believed until its own end (valid_until;
        none for a lasting fact). A temporary fact whose end passed meanwhile stays over."""
        ...

    def mark_rejected(self, memory_id: UUID) -> bool:
        """unconfirmed or quarantined -> rejected, closing its window. False if neither."""
        ...

    def lock_if_current(self, memory_id: UUID) -> bool:
        """Lock a memory for the rest of the transaction if it is still believed (active or
        conflicted, window open). A write that replaced it meanwhile holds the row until it
        commits; the check then sees the replaced version and answers False."""
        ...

    def patch_memory(
        self,
        memory_id: UUID,
        *,
        metadata: dict[str, Any] | None,
        set_expiry: bool,
        expires_at: datetime | None,
    ) -> bool:
        """Shallow-merge metadata (a key set to null is removed) and/or set expires_at.
        False if there's no such memory, or it's forgotten."""
        ...

    def expire_due(
        self, *, idle_days: int | None = None, session_days: int | None = None
    ) -> list[tuple[UUID, str | None, str]]:
        """Turn memories into tombstones, like forget, when past expires_at; with
        idle_days, when no search has returned them in that long (or since they were
        made); with session_days, when they belong to a session and are that old.
        Returns (id, user, why)."""
        ...

    def sensitivity_of(self, memory_ids: Collection[UUID]) -> set[str]:
        """Every sensitive-data label on these memories: what something built from them
        (an observation, a profile line) inherits."""
        ...

    def matching_sources(
        self,
        user_id: str,
        *,
        message_ids: list[str] | None,
        session_id: str | None,
        since: datetime | None,
        until: datetime | None,
        trust: list[str] | None,
        document_ids: list[UUID] | None = None,
    ) -> list[tuple[int, UUID, str]]:
        """(provenance id, memory id, source message id) for each unreverted, non-confirming
        source of the user's memories matching every criterion given (None: any)."""
        ...

    def sources_citing(self, user_id: str, memory_ids: list[UUID]) -> list[tuple[int, UUID, str]]:
        """Unreverted provenance rows of the user's memories (observations) whose source is
        one of these memories (source message id memory:<id>)."""
        ...

    def live_sources(self, memory_ids: list[UUID]) -> dict[UUID, set[int]]:
        """Each memory's unreverted, non-confirming provenance row ids."""
        ...

    def lock_statuses(self, memory_ids: list[UUID]) -> dict[UUID, str]:
        """Each memory's status, its row locked for the rest of the transaction."""
        ...

    def mark_sources_reverted(self, provenance_ids: list[int]) -> None:
        """Mark provenance rows reverted (they stop counting as evidence)."""
        ...

    def mark_reverted(self, memory_ids: list[UUID]) -> None:
        """Mark memories reverted: kept for history, never believed; window closed."""
        ...

    def previous_version(self, memory_id: UUID) -> UUID | None:
        """The version this memory replaced, if any."""
        ...

    def restore_version(self, memory_id: UUID, replaced_by: UUID) -> bool:
        """Make a superseded or conflicted version current again (active, until its own
        end), unless something other than replaced_by still current has replaced it.
        False if it wasn't restored."""
        ...

    def settle_disputes_with(self, reverted: list[UUID]) -> list[tuple[UUID, UUID]]:
        """Current conflicted memories that contradicted one of these (now reverted) become
        active. Returns (memory, the reverted memory it disputed)."""
        ...

    def list_users(
        self,
        *,
        user_prefix: str | None,
        contains: str | None,
        limit: int,
        current: Collection[str],
        pending: Collection[str],
        before: tuple[datetime, str] | None = None,
    ) -> list[dict[str, Any]]:
        """Users with at least one memory whose status is in `current`, most recently
        active first, at most `limit`, with counts of current and `pending` memories
        (user_id, memories, pending, last_activity)."""
        ...

    def prefetch_rows(
        self,
        user_id: str,
        *,
        limits: dict[str, int],
        deny: Collection[str],
        project: str | None = None,
    ) -> list[dict[str, Any]]:
        """A user's current memories for a call-start brief, bucketed (commitment,
        complaint, to_confirm, fact) and capped per bucket by `limits`, leaving out any
        with a denied label and, with a project, any other project's. Rows: id, kind,
        text, status, item_state, due_date, owed_by, created_at, bucket."""
        ...

    def current_among(self, memory_ids: Collection[UUID]) -> set[UUID]:
        """Which of these memories are still believed (active or conflicted, inside their
        window, not expired)."""
        ...

    def current_for_graph(self) -> Iterator[tuple[UUID, Scope, list[str]]]:
        """Every believed memory, oldest first: (id, scope, entities), to rebuild the graph."""
        ...

    def recently_active_users(self, within: timedelta) -> list[str]:
        """Users with a memory other than an observation recorded within this time."""
        ...

    def users_to_rescan(self) -> list[str | None]:
        """Every user id (None for rows with no user) with unforgotten memories or turns."""
        ...

    def rescan_rows(self, who: str | None) -> list[dict[str, Any]]:
        """The user's unforgotten memories: id, text, entities, metadata, sensitivity."""
        ...

    def excerpts_for_rescan(self, who: str | None) -> list[dict[str, Any]]:
        """Provenance rows of the user's unforgotten memories: id, source_excerpt, extra."""
        ...

    def rewrite_screened(
        self,
        memory_id: UUID,
        *,
        text: str,
        entities: list[str],
        metadata: dict[str, Any],
        sensitivity: list[str],
        embedding: np.ndarray | None,
    ) -> None:
        """Store a memory's screened text, entities, metadata and labels; a new embedding
        if given, else the old one stays."""
        ...

    def rewrite_excerpt(self, provenance_id: int, *, excerpt: Any, extra: dict[str, Any]) -> None:
        """Store a provenance row's screened excerpt and extra."""
        ...

    # --- Built on the methods above; the same for every backend -------------------------

    def existing_memory(self, memory_id: UUID) -> MemoryRecord:
        """A memory the caller knows exists (it was just written or locked)."""
        memory = self.get_memory(memory_id)
        if memory is None:
            raise LookupError(f"memory {memory_id} not found")
        return memory

    def find_similar(
        self, embedding: np.ndarray, scope: Scope, k: int, *, project: str | None = None
    ) -> list[Candidate]:
        """Current memories to compare a new fact against. Conflicted and unconfirmed
        ones are included so a later fact can settle the conflict or confirm what was
        misheard. A fact learned in a project is compared with that project's memories
        and those in no project, so one project can't replace another's."""
        return [
            Candidate(
                id=record.id,
                status=record.status,
                kind=record.kind,
                text=record.text or "",  # current memories always have text
                confidence=record.confidence,
                version=record.version,
                similarity=similarity,
                valid_from=record.valid_from,
            )
            for record, similarity in self.nearest(
                embedding,
                MemoryFilter(
                    scope=scope, reconcilable_only=True, conditions=project_condition(project)
                ),
                k,
            )
        ]


class TurnRepo(Protocol):
    """The turns table: messages an add was given, kept to search alongside memories."""

    def insert_turns(
        self,
        scope: Scope,
        messages: list,
        embeddings: np.ndarray,
        labels: Mapping[str, Collection[str]] | None = None,
    ) -> None:
        """Keep the messages an add was given. messages: memory_layer Message objects, already
        screened; labels: each message id's sensitive-data categories.

        A message already kept in the same scope, with the same id and text, is skipped:
        a client retrying an add mustn't make the same words show up twice in search.
        Ids alone aren't enough, since some clients reuse "m1" for every conversation."""
        ...

    def nearest_turns(
        self,
        embedding: np.ndarray,
        which: MemoryFilter,
        limit: int,
        *,
        query: str | None = None,
        keyword_weight: float = 0.0,
        pool: int = 50,
        rare_limit: int = 100,
    ) -> list[tuple[TurnRecord, float, float]]:
        """Turns in the scope best matching the query: (turn, similarity, keyword), best
        first by (1 - keyword_weight) * similarity + keyword_weight * keyword. keyword is
        the idf-weighted share of the query's words the turn contains, as for memories.
        Candidates: the `pool` closest by embedding (exact per scope) plus turns with one
        of the query's rare words. Only scope, user_prefix, as_of and the sensitivity
        filters apply: turns have no status. Hidden and forgotten turns never match."""
        ...

    def forget_user_turns(self, user_id: str) -> int: ...

    def forget_session_turns(self, session_id: str, agent_id: str | None) -> int:
        """Erase the session's turns stored with no user id. Returns how many."""
        ...

    def forget_turns(self, scope: Scope, message_ids: list[str]) -> int:
        """Erase these messages of exactly this scope, as forget does. Returns how many."""
        ...

    def expire_turns(self, older_than_days: int) -> list[tuple[str | None, int]]:
        """Erase turns kept longer than this, as forget does. Returns (user, how many)."""
        ...

    def hide_turns(
        self,
        user_id: str,
        *,
        session_id: str | None,
        trust: list[str] | None,
        message_ids: list[str] | None,
    ) -> int:
        """Hide the user's visible turns matching every criterion given (None: any) from
        search. Returns how many were hidden."""
        ...

    def conversation_rows(
        self, user_id: str, *, deny: Collection[str], limit: int, before_seq: int | None = None
    ) -> list[dict[str, Any]]:
        """The user's newest visible turns, newest first, at most `limit`, each with
        `denied` true if it carries a denied label."""
        ...

    def memories_for_turns(
        self, turn_ids: list[UUID], *, deny: Collection[str]
    ) -> list[tuple[UUID, UUID, str, str, str]]:
        """(turn id, memory id, status, kind, text) for memories citing each turn's
        message in the same scope, without memories carrying a denied label."""
        ...

    def rescan_rows(self, who: str | None) -> list[dict[str, Any]]:
        """The user's unforgotten turns: id, role, content, said_at, sensitivity."""
        ...

    def rewrite_screened(
        self,
        turn_id: UUID,
        *,
        content: str,
        sensitivity: list[str],
        embedding: np.ndarray | None,
    ) -> None:
        """Store a turn's screened content and labels; a new embedding if given."""
        ...


@dataclass(frozen=True)
class ActiveKey:
    """A key that isn't revoked or expired, as authentication needs it (DX-006)."""

    name: str
    secret_hash: str
    role: str
    user_prefix: str | None
    deny_sensitivity: list[str]
    access: str
    trust_ceiling: str | None


@dataclass(frozen=True)
class StoredKey:
    """An API key as listed: never its secret."""

    id: str
    name: str
    role: str
    user_prefix: str  # "*" for an admin key
    created_at: datetime
    last_used_at: datetime | None
    revoked_at: datetime | None
    deny_sensitivity: list[str]
    access: str = "erase"  # read, write or erase (auth.py)
    expires_at: datetime | None = None
    trust_ceiling: str | None = None  # the highest trust its writes may claim


class KeyRepo(Protocol):
    """The api_keys table. Hashing, roles and prefixes are decided in auth.py."""

    def insert(
        self,
        *,
        key_id: str,
        name: str,
        secret_hash: str,
        role: str,
        user_prefix: str | None,
        deny_sensitivity: list[str],
        access: str = "erase",
        expires_at: datetime | None = None,
        trust_ceiling: str | None = None,
    ) -> None:
        """Store a new key (only the secret's hash)."""
        ...

    def revoke(self, key_id: str) -> str | None:
        """Revoke an active key; its name, or None if there was none."""
        ...

    def find_active(self, key_id: str) -> ActiveKey | None:
        """The key, if it exists and isn't revoked or expired."""
        ...

    def mark_used(self, key_id: str) -> None:
        """Record that the key was used; at most once a minute is enough."""
        ...

    def list_keys(self) -> list[StoredKey]:
        """Every key, oldest first, never its secret."""
        ...


class ProfileRepo(Protocol):
    """The profiles table: one profile per user, its lines citing memory ids."""

    def upsert(
        self,
        user_id: str,
        *,
        lines: list[dict[str, Any]],
        model: str,
        prompt_version: str,
        memories_read: int,
    ) -> int:
        """Write the user's profile (a new version if one exists); returns the version."""
        ...

    def get(self, user_id: str) -> dict[str, Any] | None:
        """The stored profile row (user_id, version, lines, model, prompt_version,
        memories_read, created_at), or None."""
        ...

    def delete(self, user_id: str) -> bool:
        """Delete the user's profile; False if there was none."""
        ...

    def lines(self, user_id: str) -> list[dict[str, Any]] | None:
        """The stored profile's lines, or None."""
        ...

    def rewrite_lines(self, user_id: str, lines: list[dict[str, Any]]) -> None:
        """Replace the stored profile's lines (rescreening), keeping its version."""
        ...


class ImportRepo(Protocol):
    """The imports table: which source versions were imported, never their content."""

    def insert_version(
        self,
        *,
        user_id: str,
        source_id: str,
        kind: str,
        version: str,
        message_ids: list[str],
        facts_extracted: int,
    ) -> UUID | None:
        """Record an imported source version; None if that version is already recorded
        (and not reverted)."""
        ...

    def current(self, user_id: str, source_id: str, version: str) -> UUID | None:
        """The id of this source version's unreverted import, or None."""
        ...

    def imported_message_ids(self, user_id: str, source_id: str) -> Collection[str]:
        """Every message id unreverted imports of this source wrote."""
        ...

    def list_imports(
        self, user_id: str, *, kind: str | None, source_id: str | None, limit: int
    ) -> list[dict[str, Any]]:
        """The user's imports (rows of the imports table), newest first."""
        ...

    def mark_reverted(self, import_ids: list[UUID]) -> None:
        """Mark imports reverted; the version may then be imported again."""
        ...

    def forget_user(self, user_id: str) -> int:
        """Delete the user's import records; how many there were."""
        ...

    def all_message_ids(self, user_id: str) -> Collection[str]:
        """Every message id any of the user's imports wrote, reverted ones included."""
        ...

    def remember_forgotten(self, message_hashes: Collection[str]) -> None:
        """Keep these hashes of a forgotten user's imported messages (see
        memory/imports.py forgotten_key), so importing them again skips them."""
        ...

    def forgotten_among(self, message_hashes: Collection[str]) -> Collection[str]:
        """Those of these hashes that belong to messages of a forgotten user."""
        ...


@dataclass(frozen=True)
class NewChunk:
    """A chunk to store: its slice of the version's text, embedding and screening."""

    ordinal: int
    text: str
    heading: str | None
    char_start: int
    char_end: int
    embedding: np.ndarray
    status: str  # active, or quarantined by the write policy
    sensitivity: frozenset[str]


class DocumentRepo(Protocol):
    """The documents, document_versions and chunks tables."""

    def lock_source(self, key: str) -> None:
        """Serialise ingests of one source (key: scope and external id, or content
        hash) until the transaction ends, so two at once can't both add it."""
        ...

    def find_by_external_id(self, scope: Scope, external_id: str) -> dict[str, Any] | None:
        """The scope's document with this external id (id, status), forgotten ones aside."""
        ...

    def find_by_content(self, scope: Scope, content_hash: str) -> dict[str, Any] | None:
        """A document of the scope without an external id whose current version has
        this content hash (id, status), or None."""
        ...

    def current_version(self, document_id: UUID) -> dict[str, Any] | None:
        """The document's current version (id, version, content_hash), or None."""
        ...

    def latest_version_number(self, document_id: UUID) -> int:
        """The highest version number the document has had (0 if none)."""
        ...

    def insert_document(
        self,
        scope: Scope,
        *,
        source_type: str,
        external_id: str | None,
        title: str | None,
        trust: str,
        metadata: dict[str, Any],
        expires_at: datetime | None,
        connector_id: UUID | None = None,
    ) -> UUID:
        """A new active document; its id."""
        ...

    def update_document(
        self,
        document_id: UUID,
        *,
        title: str | None,
        metadata: dict[str, Any] | None,
        expires_at: datetime | None,
    ) -> None:
        """Make the document active again (a deleted one comes back), with a new title,
        metadata or expiry where given."""
        ...

    def supersede_current(self, document_id: UUID) -> UUID | None:
        """Mark the current version superseded and its chunks superseded, their validity
        ending now; the version's id, or None if there was none."""
        ...

    def insert_version(
        self,
        document_id: UUID,
        *,
        version: int,
        content_hash: str,
        text: str,
        mime_type: str | None,
        byte_size: int | None,
        source_revision: str | None,
        fetched_at: datetime | None,
        extractor: str,
        extractor_version: str,
    ) -> UUID:
        """A new current version; its id."""
        ...

    def insert_chunks(
        self,
        version_id: UUID,
        document_id: UUID,
        scope: Scope,
        *,
        trust: str,
        chunks: Sequence[NewChunk],
        expires_at: datetime | None,
    ) -> list[UUID]:
        """Store a version's chunks, with the document's scope and trust; their ids in order."""
        ...

    def chunks_to_extract(
        self, version_id: UUID, limit: int, *, stale_seconds: float
    ) -> list[dict[str, Any]]:
        """Claim up to `limit` active chunks of the version not yet read for facts, in
        order: id, heading, text. Chunks another ingest claimed less than stale_seconds
        ago are skipped, so two ingests of a document don't both pay to read them.
        Quarantined chunks never are."""
        ...

    def release_claims(self, chunk_ids: list[UUID]) -> None:
        """Chunks claimed but not read after all (the LLM failed): free for the next."""
        ...

    def count_to_extract(self, version_id: UUID) -> int:
        """How many active chunks of the version are not yet read for facts."""
        ...

    def mark_extracted(self, chunk_ids: list[UUID]) -> None:
        """Record that facts were extracted from these chunks."""
        ...

    def version_checked(self, version_id: UUID) -> bool:
        """Whether the version's facts were already compared with the version before."""
        ...

    def mark_version_checked(self, version_id: UUID) -> None:
        """Record that the version's facts were compared with the version before."""
        ...

    def taught_only_by_earlier_versions(
        self, document_id: UUID, current_version_id: UUID
    ) -> list[UUID]:
        """Believed memories, not flagged yet, whose every live source is a chunk of an
        earlier version of this document: no source on the current version, on another
        document, in a conversation, and no person's confirmation."""
        ...

    def restated_by_version(self, document_id: UUID, current_version_id: UUID) -> list[UUID]:
        """Flagged memories the current version states again (a live source on it)."""
        ...

    def set_source_changed(self, memory_ids: list[UUID], changed: bool) -> None:
        """Flag memories (source_changed_at now), or clear the flag."""
        ...

    def remove_document(self, document_id: UUID, status: str) -> int:
        """Mark the document, its current version and its live chunks deleted or
        reverted, the chunks' windows closing now; how many chunks. A reverted
        document's superseded chunks are marked reverted too."""
        ...

    def list_documents(
        self,
        user_id: str,
        *,
        include_forgotten: bool,
        limit: int,
        before: tuple[datetime, UUID] | None = None,
    ) -> list[dict[str, Any]]:
        """The user's documents, most recently updated first, each with its latest
        version, that version's chunk counts and how many memories cite the document."""
        ...

    def get_document(self, document_id: UUID) -> dict[str, Any] | None:
        """One document row, or None."""
        ...

    def versions(self, document_id: UUID) -> list[dict[str, Any]]:
        """The document's versions, oldest first, each with how many memories cite it."""
        ...

    def chunk_spans(self, document_id: UUID) -> list[dict[str, Any]]:
        """Every chunk of the document: ids, version, ordinal, offsets and status; never
        its text."""
        ...

    def chunks_of_version(self, version_id: UUID) -> list[dict[str, Any]]:
        """One version's chunks, text included, in order."""
        ...

    def chunk_terms(self, query: str, which: ChunkFilter, rare_limit: int = 100) -> QueryTerms:
        """The query's words (stemmed, stop words dropped) that chunks the filter allows
        contain, weighted with scoring.idf over those chunks; rare_words lists those in
        at most rare_limit chunks. No entities: chunks have none extracted."""
        ...

    def chunk_candidates(
        self, embedding: np.ndarray, terms: QueryTerms, which: ChunkFilter, limit: int
    ) -> list[ScoredChunk]:
        """The `limit` chunks closest by embedding (exact within the filter's scope),
        plus every chunk containing one of the rare words, each with cosine similarity
        and keyword (the idf-weighted share of terms.words it contains). Best first."""
        ...

    def forget_user(self, user_id: str) -> tuple[int, int]:
        """Tombstone the user's documents, their versions and chunks; (documents,
        chunks) newly forgotten."""
        ...

    def documents_of_connector(self, connector_id: UUID) -> list[UUID]:
        """Every document the connector pushed, whatever its status."""
        ...

    def unowned_in_session(self, session_id: str, agent_id: str | None) -> list[UUID]:
        """Every document of the session stored with no user id."""
        ...

    def forget_documents(self, document_ids: list[UUID]) -> tuple[int, int]:
        """Tombstone these documents with their versions and chunks; (documents,
        chunks) newly forgotten."""
        ...

    def expire_due(self) -> list[tuple[UUID, str | None, int]]:
        """Tombstone every document past expires_at with its versions and chunks;
        (document id, user id, chunks forgotten) for each."""
        ...


class ConnectorRepo(Protocol):
    """The connectors table: outside programs that push documents. No credentials."""

    def insert(self, scope: Scope, *, type: str, name: str, created_by: str) -> UUID:
        """A new active connector; its id."""
        ...

    def get(self, connector_id: UUID) -> dict[str, Any] | None:
        """One connector with its document counts by status (documents), or None."""
        ...

    def list_connectors(
        self, user_id: str, *, include_disconnected: bool, limit: int
    ) -> list[dict[str, Any]]:
        """The user's connectors, newest first, each with document counts."""
        ...

    def set_status(self, connector_id: UUID, status: str) -> bool:
        """Change an active or paused connector's status; False if it is
        disconnected already or already has that status."""
        ...

    def record_sync(self, connector_id: UUID, counts: dict[str, Any]) -> None:
        """Keep the last sync's counts (as the connector reported them)."""
        ...

    def disconnect_session(self, session_id: str, agent_id: str | None) -> list[UUID]:
        """As disconnect_user, for the session's connectors with no user id."""
        ...

    def disconnect_user(self, user_id: str) -> list[UUID]:
        """Forget: disconnect the user's connectors and erase every one's name and last
        sync report. Returns the ids of those this disconnected."""
        ...


class ExportRepo(Protocol):
    """Everything stored about one user, table by table (memory/export.py)."""

    @property
    def kinds(self) -> tuple[str, ...]:
        """The kinds of row an export holds, in the order they are exported."""
        ...

    def page(
        self, kind: str, user_id: str, *, after: str | None, limit: int
    ) -> list[tuple[str, dict[str, Any]]]:
        """Up to limit of the user's rows of this kind after the key `after` (None:
        from the start), in key order: (key, row) pairs, the row as JSON-ready values.
        Forgotten rows and search-only columns (embeddings) are left out."""
        ...


class IdempotencyRepo(Protocol):
    """Requests sent with an Idempotency-Key (POST /memories/add), and their answers."""

    def begin(
        self,
        caller: str,
        key: str,
        *,
        user_id: str | None,
        request_hash: str,
        stale_seconds: float,
    ) -> tuple[Literal["new", "running", "done", "mismatch"], dict[str, Any] | None]:
        """Start the request, or say why not: "running" (the first is still running),
        "done" with its answer, or "mismatch" (the key was used for another body). A
        running one older than stale_seconds is taken over ("new")."""
        ...

    def finish(self, caller: str, key: str, response: dict[str, Any]) -> None: ...

    def abandon(self, caller: str, key: str) -> None:
        """The request failed: a retry with the key runs it again."""
        ...

    def forget_user(self, user_id: str) -> int: ...

    def expire(self, older_than_hours: float) -> int:
        """Delete answers kept longer than this. Returns how many."""
        ...


class JobRepo(Protocol):
    """The jobs table: work run after the request that asked for it (memory/jobs.py)."""

    def insert(
        self,
        *,
        kind: str,
        user_id: str | None,
        actor: str,
        request: dict[str, Any],
        data: bytes | None,
        started_seq: int,
    ) -> UUID: ...

    def claim(
        self, *, job_id: UUID | None, waited_seconds: float, stale_seconds: float
    ) -> dict[str, Any] | None:
        """Take one job to run (this one, or the oldest): queued for at least
        waited_seconds, or running for longer than stale_seconds (its process died).
        None if there is none, or another process took it."""
        ...

    def finish(
        self, job_id: UUID, *, status: str, result: dict[str, Any] | None, error: str | None
    ) -> None:
        """End a job, dropping its request and data."""
        ...

    def requeue(self, job_id: UUID, *, error: str) -> None: ...

    def get(self, job_id: UUID) -> dict[str, Any] | None: ...

    def forget_user(self, user_id: str) -> int:
        """Clear every job's request, data and result for the user; cancel queued ones."""
        ...


class VectorRepo(Protocol):
    """Which embedding model made the stored vectors, and rewriting them (reembed.py)."""

    def model(self) -> str | None:
        """The recorded model, or None before one was recorded."""
        ...

    def set_model(self, name: str) -> None: ...

    def record_if_unset(self, name: str) -> None:
        """Record this model unless one is recorded already."""
        ...

    def count(self, kind: str) -> int:
        """Rows of this kind (memory, turn, chunk) that hold a vector."""
        ...

    def page(self, kind: str, *, after: str | None, limit: int) -> list[tuple[str, str]]:
        """(id, the text it was embedded from), in id order, after an id."""
        ...

    def set_embeddings(self, kind: str, rows: list[tuple[str, Any]]) -> None:
        """Replace these rows' vectors."""
        ...


class Session(Protocol):
    """One unit of work on one connection."""

    @property
    def audit(self) -> AuditRepo: ...

    @property
    def memories(self) -> MemoryRepo: ...

    @property
    def turns(self) -> TurnRepo: ...

    @property
    def keys(self) -> KeyRepo: ...

    @property
    def profiles(self) -> ProfileRepo: ...

    @property
    def imports(self) -> ImportRepo: ...

    @property
    def documents(self) -> DocumentRepo: ...

    @property
    def connectors(self) -> ConnectorRepo: ...

    @property
    def export(self) -> ExportRepo: ...

    @property
    def vectors(self) -> VectorRepo: ...

    @property
    def jobs(self) -> JobRepo: ...

    @property
    def idempotency(self) -> IdempotencyRepo: ...

    def lock_scope(self, scope: Scope) -> AbstractContextManager[None]:
        """Serialise new-fact writes for one owner (a user, else agent and session).
        Taken before the write's transaction opens and held until the block ends."""
        ...

    def transaction(self, *, force_rollback: bool = False) -> AbstractContextManager[object]:
        """A block whose writes commit together (or roll back on error, or always
        with force_rollback). Nested blocks are savepoints."""
        ...


Readiness = Literal["ok", "unreachable", "not migrated", "embedding model changed"]


class MigrationError(RuntimeError):
    """The database's schema history doesn't match this code's migrations: a shipped
    migration changed, or a newer version migrated the database."""


class Storage(Protocol):
    """Hands out sessions; owns the connections behind them."""

    # Exceptions the API answers with 503 (no free connection: retry) and 422 (the
    # database refused a value the request carried).
    busy_errors: tuple[type[Exception], ...]
    value_errors: tuple[type[Exception], ...]

    def session(self) -> AbstractContextManager[Session]: ...

    def migrate(self, *, lock_timeout_seconds: float = 10.0) -> list[str]:
        """Apply pending migrations, each once, in order, each file all or nothing;
        return their names. Safe to run from two processes at once. Refuses (before
        applying anything) if the recorded history doesn't match the files."""
        ...

    def pending_migrations(self) -> list[str]:
        """The migrations not applied yet."""
        ...

    def readiness(self, embedding_model: str | None = None) -> Readiness:
        """Whether the database answers, its schema is in place, and (given the
        configured embedding model) its vectors were made by that model. The first
        check records the model when none is."""
        ...

    def close(self) -> None: ...

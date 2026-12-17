"""Ingesting documents: text an application hands memory_layer to read, kept as immutable
versions cut into chunks that search can return next to memories and turns.

    bytes or text -> extract -> normalise -> screen -> content hash
      -> same as the current version? unchanged, nothing written
      -> chunk -> write policy per chunk (quarantine instruction-like text)
      -> embed (no connection held) -> one transaction: version, chunks, audit entry

Documents are external content: trust `external` unless an admin says otherwise, every
chunk screened by the write policy, and sensitive values cut out before anything is
stored, as for conversation turns. Audit entries hold ids and counts only: no title,
text or hash, since the log outlives a forget.
"""

from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, Field

from memory_layer.audit.chain import AuditAction, AuditEntry
from memory_layer.audit.log import NewEntry, append_entries, append_entry
from memory_layer.config import Settings
from memory_layer.connections import DB, checkout
from memory_layer.documents.chunking import chunk
from memory_layer.documents.extract import (
    TEXT,
    Extracted,
    Limits,
    TooLarge,
    extract,
    mime_type_of,
)
from memory_layer.documents.normalise import content_hash, normalise
from memory_layer.embeddings import Embedder
from memory_layer.llm.client import LLMError
from memory_layer.memory import policy
from memory_layer.memory.models import AddResult, FailedFact, Scope
from memory_layer.memory.owners import check_not_forgotten, write_window
from memory_layer.memory.revert import RevertCriteria, RevertReport, revert_sources
from memory_layer.memory.sensitive import screen_text
from memory_layer.memory.write import DocumentChunk, MemoryWriter
from memory_layer.storage import Session
from memory_layer.storage.base import NewChunk

SourceType = Literal["text", "upload", "url", "gdrive", "webhook"]


# A chunk claimed for extraction longer ago than this is free again: the ingest that
# claimed it died (a request runs at most MEMORY_LAYER_LLM_REQUEST_BUDGET_SECONDS, 300).
CLAIM_SECONDS = 900.0


class EmptyDocument(ValueError):
    """Nothing left to store once the text is extracted and normalised (422)."""


class RefusedContent(ValueError):
    """The document holds data this server is set to refuse (422)."""


class IngestResult(BaseModel):
    document_id: UUID
    version_id: UUID
    version: int
    status: Literal["added", "new_version", "unchanged"] = Field(
        description="added: a new document. new_version: its content changed. "
        "unchanged: this content is already its current version; nothing was written."
    )
    chunks: int
    chunks_quarantined: int = Field(
        description="Chunks the write policy held back: they read like instructions to "
        "the agent, and search leaves them out."
    )
    facts: AddResult | None = Field(
        default=None,
        description="What learning facts from the chunks did (extract_facts): the same as "
        "an add's result. None when facts weren't extracted.",
    )
    facts_flagged: int = Field(
        default=0,
        description="Memories only an earlier version stated, flagged source_changed now "
        "that the document no longer says them.",
    )
    facts_reverted: int = Field(
        default=0,
        description="The same, reverted instead (MEMORY_LAYER_DOCUMENT_CHANGED_FACTS=revert).",
    )
    chunks_pending: int = Field(
        default=0,
        description="Active chunks whose facts aren't extracted yet (over the per-ingest "
        "cap, or after a failure). Send the same document again to continue.",
    )


class DocumentVersionOut(BaseModel):
    id: UUID
    version: int
    status: str
    mime_type: str | None
    byte_size: int | None
    source_revision: str | None
    extractor: str
    extractor_version: str
    content_hash: str | None
    created_at: datetime
    fetched_at: datetime | None
    superseded_at: datetime | None
    forgotten_at: datetime | None
    facts_learned: int


class ChunkSpan(BaseModel):
    id: UUID
    version_id: UUID
    ordinal: int
    char_start: int
    char_end: int
    status: str
    sensitivity: list[str]


class DocumentSummary(BaseModel):
    id: UUID
    user_id: str | None
    agent_id: str | None
    session_id: str | None
    source_type: str
    external_id: str | None
    title: str | None
    trust: str
    status: str
    created_at: datetime
    updated_at: datetime
    expires_at: datetime | None
    version_id: UUID | None
    version: int | None
    mime_type: str | None
    byte_size: int | None
    chunks: int
    chunks_quarantined: int
    facts_learned: int = Field(description="Memories citing one of the document's chunks.")


class DocumentDetail(BaseModel):
    id: UUID
    user_id: str | None
    agent_id: str | None
    session_id: str | None
    source_type: str
    connector_id: UUID | None
    external_id: str | None
    title: str | None
    trust: str
    status: str
    metadata: dict[str, Any]
    created_at: datetime
    updated_at: datetime
    deleted_at: datetime | None
    expires_at: datetime | None
    forgotten_at: datetime | None
    versions: list[DocumentVersionOut]
    chunks: list[ChunkSpan] = Field(description="Ids and offsets only, never the text.")
    audit: list[AuditEntry]


@dataclass(frozen=True)
class DocumentInput:
    """What a caller sent: text, or a file's bytes with its declared type and name."""

    text: str | None = None
    data: bytes | None = None
    content_type: str | None = None
    filename: str | None = None


class DocumentIngester:
    def __init__(self, embedder: Embedder, settings: Settings) -> None:
        self._embedder = embedder
        self._settings = settings

    def ingest(
        self,
        db: DB,
        scope: Scope,
        given: DocumentInput,
        *,
        source_type: SourceType,
        actor: str,
        external_id: str | None = None,
        title: str | None = None,
        trust: str = "external",
        metadata: dict[str, Any] | None = None,
        expires_at: datetime | None = None,
        source_revision: str | None = None,
        fetched_at: datetime | None = None,
        writer: MemoryWriter | None = None,
        connector_id: UUID | None = None,
    ) -> IngestResult:
        """db: a session, or a source of pooled ones (none is held while embedding or
        while the LLM works). With a writer, facts are learned from the chunks not read
        yet: on a new version all of them, on content sent again what is left."""
        with write_window(db):
            return self._ingest(
                db,
                scope,
                given,
                source_type=source_type,
                actor=actor,
                external_id=external_id,
                title=title,
                trust=trust,
                metadata=metadata,
                expires_at=expires_at,
                source_revision=source_revision,
                fetched_at=fetched_at,
                writer=writer,
                connector_id=connector_id,
            )

    def _ingest(
        self,
        db: DB,
        scope: Scope,
        given: DocumentInput,
        *,
        source_type: SourceType,
        actor: str,
        external_id: str | None,
        title: str | None,
        trust: str,
        metadata: dict[str, Any] | None,
        expires_at: datetime | None,
        source_revision: str | None,
        fetched_at: datetime | None,
        writer: MemoryWriter | None,
        connector_id: UUID | None,
    ) -> IngestResult:
        stored = self._store(
            db,
            scope,
            given,
            source_type=source_type,
            actor=actor,
            external_id=external_id,
            title=title,
            trust=trust,
            metadata=metadata,
            expires_at=expires_at,
            source_revision=source_revision,
            fetched_at=fetched_at,
            connector_id=connector_id,
        )
        if writer is not None:
            facts = self._learn(db, writer, scope, stored, title=title, actor=actor)
            stored = stored.model_copy(update={"facts": facts})
        with checkout(db) as session:
            pending = session.documents.count_to_extract(stored.version_id)
        stored = stored.model_copy(update={"chunks_pending": pending})
        # Which earlier facts the new version no longer states is known only once all
        # of it is read; without extraction nothing will be, so it's decided now.
        if writer is None or pending == 0:
            stored = self._check_sources(db, scope, stored, actor=actor)
        return stored

    def _check_sources(
        self, db: DB, scope: Scope, stored: "IngestResult", *, actor: str
    ) -> "IngestResult":
        """Once per version: flag (or revert) the memories only earlier versions of the
        document stated, and clear the flag of any this version states again."""
        with checkout(db) as session, session.transaction():
            documents = session.documents
            if documents.version_checked(stored.version_id):
                return stored
            documents.mark_version_checked(stored.version_id)
            restated = documents.restated_by_version(stored.document_id, stored.version_id)
            if restated:
                documents.set_source_changed(restated, False)
            changed = documents.taught_only_by_earlier_versions(
                stored.document_id, stored.version_id
            )
            revert = self._settings.document_changed_facts == "revert" and scope.user_id
            if changed and not revert:
                documents.set_source_changed(changed, True)
            entries = [
                NewEntry(
                    action=AuditAction.UPDATE,
                    actor=actor,
                    user_id=scope.user_id,
                    memory_id=memory_id,
                    reason=reason,
                    payload={
                        "source_changed": flagged,
                        "document_id": str(stored.document_id),
                        "version_id": str(stored.version_id),
                    },
                )
                for memory_ids, flagged, reason in (
                    (restated, False, "its document states it again"),
                    ([] if revert else changed, True, "its document no longer states it"),
                )
                for memory_id in memory_ids
            ]
            append_entries(session, entries)
            if changed and revert and scope.user_id:
                revert_sources(
                    session,
                    scope.user_id,
                    RevertCriteria(document_ids=[stored.document_id]),
                    reason="its document no longer states it",
                    actor=actor,
                    only_memories=changed,
                    summary_extra={
                        "document_id": str(stored.document_id),
                        "version_id": str(stored.version_id),
                    },
                )
        if revert:
            return stored.model_copy(update={"facts_reverted": len(changed)})
        return stored.model_copy(update={"facts_flagged": len(changed)})

    def _learn(
        self,
        db: DB,
        writer: MemoryWriter,
        scope: Scope,
        stored: "IngestResult",
        *,
        title: str | None,
        actor: str,
    ) -> AddResult:
        """Extract facts from the version's unread active chunks, a few per LLM call, up
        to the per-ingest cap. A chunk is marked read once its facts are written; a
        chunk with a fact that couldn't be written stays unread, so sending the document
        again retries it (facts already written are recognised, not stored twice)."""
        settings = self._settings
        with checkout(db) as session, session.transaction():
            # Claimed, so an ingest of the same document running now skips them.
            todo = session.documents.chunks_to_extract(
                stored.version_id,
                settings.document_max_extract_chunks,
                stale_seconds=CLAIM_SECONDS,
            )
            row = session.documents.get_document(stored.document_id)
            if title is None:
                title = row["title"] if row else None
            trust = "user" if row and row["trust"] == "user" else "external"
        total = AddResult(changes=[], facts_extracted=0, facts_dropped=0, failed=[])
        unread: list[UUID] = []  # claimed but not read after all: freed for the next ingest
        try:
            self._learn_claimed(db, writer, scope, stored, todo, total, unread, title, trust, actor)
        except BaseException:
            unread[:] = [row["id"] for row in todo]
            raise
        finally:
            if unread:
                with checkout(db) as session, session.transaction():
                    session.documents.release_claims(unread)
        return total

    def _learn_claimed(
        self,
        db: DB,
        writer: MemoryWriter,
        scope: Scope,
        stored: "IngestResult",
        todo: list[dict[str, Any]],
        total: AddResult,
        unread: list[UUID],
        title: str | None,
        trust: Literal["user", "external"],
        actor: str,
    ) -> None:
        per_call = self._settings.document_extract_chunks_per_call
        for start in range(0, len(todo), per_call):
            batch = [
                DocumentChunk(id=row["id"], heading=row["heading"], text=row["text"])
                for row in todo[start : start + per_call]
            ]
            try:
                result = writer.add_from_document(
                    db,
                    batch,
                    scope,
                    actor,
                    title=title,
                    document_id=stored.document_id,
                    version_id=stored.version_id,
                    trust=trust,
                )
            except LLMError as exc:
                # Stop here: the rest stay unread, for the next send to pick up.
                total.failed.extend(
                    FailedFact(source_message_id=f"chunk:{c.id}", error=str(exc)) for c in batch
                )
                unread.extend(row["id"] for row in todo[start:])
                break
            total.changes.extend(result.changes)
            total.facts_extracted += result.facts_extracted
            total.facts_dropped += result.facts_dropped
            total.failed.extend(result.failed)
            unwritten = {f.source_message_id for f in result.failed}
            done = [c.id for c in batch if f"chunk:{c.id}" not in unwritten]
            unread.extend(c.id for c in batch if f"chunk:{c.id}" in unwritten)
            if done:
                with checkout(db) as session, session.transaction():
                    session.documents.mark_extracted(done)

    def _store(
        self,
        db: DB,
        scope: Scope,
        given: DocumentInput,
        *,
        source_type: SourceType,
        actor: str,
        external_id: str | None,
        title: str | None,
        trust: str,
        metadata: dict[str, Any] | None,
        expires_at: datetime | None,
        source_revision: str | None,
        fetched_at: datetime | None,
        connector_id: UUID | None = None,
    ) -> IngestResult:
        extracted = self._extract(given)
        found = screen_text(normalise(extracted.text), self._settings.sensitive_data)
        if "health" in found.blocked:
            raise RefusedContent(
                "the document mentions health details, which this server is set to refuse "
                "(MEMORY_LAYER_SENSITIVE_DATA__HEALTH=block)"
            )
        text = found.text
        if not text:
            raise EmptyDocument("the document has no text once extracted")
        digest = content_hash(text)
        byte_size = len(given.data) if given.data is not None else len(text.encode())

        # A retried ingest of the same content costs one read, not an embedding pass.
        with checkout(db) as session:
            known = self._existing(session, scope, external_id, digest)
            if known is not None and _unchanged_content(known, digest):
                return self._unchanged(session, known)

        pieces = chunk(
            text,
            target_tokens=self._settings.chunk_target_tokens,
            overlap_tokens=self._settings.chunk_overlap_tokens,
        )
        if not pieces:
            raise EmptyDocument("the document has no text to search once cut into chunks")
        embedded = [
            "\n".join(part for part in (title, piece.heading, piece.text) if part)
            for piece in pieces
        ]
        vectors = self._embedder.embed(embedded)
        new_chunks = []
        for piece, vector in zip(pieces, vectors, strict=True):
            # Documents are untrusted: a chunk that reads like an order to the agent is
            # held back, as a fact from a tool result would be.
            rule = (
                policy.screen([piece.text], "external")
                if self._settings.write_policy_enabled
                else None
            )
            labels = screen_text(piece.text, self._settings.sensitive_data).labels
            new_chunks.append(
                NewChunk(
                    ordinal=piece.ordinal,
                    text=piece.text,
                    heading=piece.heading,
                    char_start=piece.char_start,
                    char_end=piece.char_end,
                    embedding=vector,
                    status="quarantined" if rule else "active",
                    sensitivity=frozenset(labels),
                )
            )

        with checkout(db) as session, session.lock_scope(scope), session.transaction():
            check_not_forgotten(session, scope.user_id)  # memory/owners.py
            # Serialised per source, and checked again: another ingest of it may have
            # committed while this one was embedding.
            session.documents.lock_source(_source_key(scope, external_id, digest))
            known = self._existing(session, scope, external_id, digest)
            if known is not None and _unchanged_content(known, digest):
                return self._unchanged(session, known)
            if known is None:
                document_id = session.documents.insert_document(
                    scope,
                    source_type=source_type,
                    external_id=external_id,
                    title=title,
                    trust=trust,
                    metadata=metadata or {},
                    expires_at=expires_at,
                    connector_id=connector_id,
                )
                status: Literal["added", "new_version"] = "added"
                replaced = None
            else:
                document_id = known[0]["id"]
                session.documents.update_document(
                    document_id, title=title, metadata=metadata, expires_at=expires_at
                )
                replaced = session.documents.supersede_current(document_id)
                status = "new_version"
            number = session.documents.latest_version_number(document_id) + 1
            version_id = session.documents.insert_version(
                document_id,
                version=number,
                content_hash=digest,
                text=text,
                mime_type=extracted.mime_type,
                byte_size=byte_size,
                source_revision=source_revision,
                fetched_at=fetched_at,
                extractor=extracted.extractor,
                extractor_version=extracted.extractor_version,
            )
            document_trust = trust if known is None else self._trust_of(session, document_id)
            session.documents.insert_chunks(
                version_id,
                document_id,
                scope,
                trust=document_trust,
                chunks=new_chunks,
                expires_at=expires_at,
            )
            quarantined = sum(1 for c in new_chunks if c.status == "quarantined")
            append_entry(
                session,
                action=AuditAction.DOC_ADD if status == "added" else AuditAction.DOC_VERSION,
                actor=actor,
                user_id=scope.user_id,
                reason="document added" if status == "added" else "document changed",
                payload={
                    "document_id": str(document_id),
                    "version_id": str(version_id),
                    "version": number,
                    "replaced_version_id": str(replaced) if replaced else None,
                    "source_type": source_type,
                    "mime_type": extracted.mime_type,
                    "byte_size": byte_size,
                    "chunks": len(new_chunks),
                    "chunks_quarantined": quarantined,
                    "values_removed": dict(sorted(found.removed.items())),
                    "trust": document_trust,
                    **({"connector_id": str(connector_id)} if connector_id else {}),
                },
            )
        return IngestResult(
            document_id=document_id,
            version_id=version_id,
            version=number,
            status=status,
            chunks=len(new_chunks),
            chunks_quarantined=quarantined,
        )

    def _extract(self, given: DocumentInput) -> Extracted:
        settings = self._settings
        if given.data is not None:
            if len(given.data) > settings.document_max_bytes:
                raise TooLarge(f"the file is over {settings.document_max_bytes} bytes")
            mime_type = mime_type_of(given.content_type, given.filename)
            return extract(
                given.data,
                mime_type,
                Limits(
                    max_chars=settings.document_max_chars,
                    max_pdf_pages=settings.document_max_pdf_pages,
                    max_unpacked_bytes=settings.document_max_unpacked_bytes,
                    max_seconds=settings.document_max_extract_seconds,
                ),
            )
        text = given.text or ""
        if len(text) > settings.document_max_chars:
            raise TooLarge(f"the text is over {settings.document_max_chars} characters")
        return Extracted(text=text, mime_type=TEXT, extractor="text", extractor_version="1")

    @staticmethod
    def _existing(
        session: Session, scope: Scope, external_id: str | None, digest: str
    ) -> "_Known | None":
        """(document, its current version) this ingest belongs to, or None for a new one.
        With an external id, that source's document; without, one holding this content."""
        documents = session.documents
        found = (
            documents.find_by_external_id(scope, external_id)
            if external_id is not None
            else documents.find_by_content(scope, digest)
        )
        if found is None:
            return None
        return found, documents.current_version(found["id"])

    @staticmethod
    def _unchanged(session: Session, known: "_Known") -> IngestResult:
        document, version = known
        assert version is not None
        chunks = session.documents.chunks_of_version(version["id"])
        return IngestResult(
            document_id=document["id"],
            version_id=version["id"],
            version=version["version"],
            status="unchanged",
            chunks=len(chunks),
            chunks_quarantined=sum(1 for c in chunks if c["status"] == "quarantined"),
        )

    @staticmethod
    def _trust_of(session: Session, document_id: UUID) -> str:
        row = session.documents.get_document(document_id)
        return row["trust"] if row else "external"


# A document this ingest belongs to, and its current version (None if it has none).
_Known = tuple[dict[str, Any], dict[str, Any] | None]


def _unchanged_content(known: _Known | None, digest: str) -> bool:
    """Nothing to do: the document is active and this is already its current content.
    A deleted document sent again comes back, with a new version and an audit entry."""
    if known is None:
        return False
    document, version = known
    return (
        document["status"] == "active" and version is not None and version["content_hash"] == digest
    )


def _source_key(scope: Scope, external_id: str | None, digest: str) -> str:
    identity = f"id:{external_id}" if external_id is not None else f"hash:{digest}"
    return f"document:{scope.user_id}:{scope.agent_id}:{scope.session_id}:{identity}"


# --- Reading ----------------------------------------------------------------------------


def list_documents(
    session: Session,
    user_id: str,
    *,
    actor: str,
    limit: int,
    include_forgotten: bool = False,
    before: tuple[datetime, UUID] | None = None,
) -> list[DocumentSummary]:
    """The user's documents, newest change first. Titles are shown, so the read is an
    ACCESS in the audit log (document ids only)."""
    rows = session.documents.list_documents(
        user_id, include_forgotten=include_forgotten, limit=limit, before=before
    )
    documents = [DocumentSummary.model_validate(row) for row in rows]
    if documents:
        append_entry(
            session,
            action=AuditAction.ACCESS,
            actor=actor,
            user_id=user_id,
            reason="documents listed",
            payload={"document_ids": [str(d.id) for d in documents]},
        )
    return documents


def get_document(
    session: Session, document_id: UUID, *, actor: str, deny: Collection[str] = ()
) -> DocumentDetail | None:
    """A document's versions, chunk spans (never text) and audit entries."""
    row = session.documents.get_document(document_id)
    if row is None:
        return None
    detail = DocumentDetail(
        **row,
        versions=[
            DocumentVersionOut.model_validate(v) for v in session.documents.versions(document_id)
        ],
        chunks=[
            ChunkSpan.model_validate(c)
            for c in session.documents.chunk_spans(document_id)
            if not set(c["sensitivity"]) & set(deny)
        ],
        audit=session.audit.entries_for_document(document_id),
    )
    append_entry(
        session,
        action=AuditAction.ACCESS,
        actor=actor,
        user_id=row["user_id"],
        reason="document read",
        payload={"document_id": str(document_id)},
    )
    return detail


def expire_documents(session: Session, *, actor: str) -> list[UUID]:
    """Tombstone every document past its expires_at, with its versions and chunks: one
    EXPIRE entry each (ids and counts). Returns their ids."""
    with session.transaction():
        expired = session.documents.expire_due()
        append_entries(
            session,
            [
                NewEntry(
                    action=AuditAction.EXPIRE,
                    actor=actor,
                    user_id=user_id,
                    reason="document expired",
                    payload={"document_id": str(document_id), "chunks_forgotten": chunks},
                )
                for document_id, user_id, chunks in expired
            ],
        )
    return [document_id for document_id, _, _ in expired]


# --- Deleting and reverting --------------------------------------------------------------


class DeleteReceipt(BaseModel):
    """What deleting a document undid. Keep it: audit_seq and chain_head let
    GET /audit/verify prove the log still holds this entry."""

    document_id: UUID
    revert_id: UUID
    dry_run: bool
    chunks_removed: int
    memories_reverted: list[UUID]
    memories_restored: list[UUID]
    memories_kept: list[UUID] = Field(
        description="Memories with other sources too: they stay, without this one."
    )
    audit_seq: int | None
    chain_head: str | None


def delete_document(
    session: Session,
    document_id: UUID,
    *,
    reason: str,
    actor: str,
    dry_run: bool = False,
    graph=None,
) -> DeleteReceipt | None:
    """The document is gone: its chunks stop being returned (as_of before now still
    shows them), facts it alone taught are reverted and what they replaced comes back,
    facts with other sources stay without it. One DOC_DELETE entry closes it. Its text
    is kept: erasing it is what forget does. None if there's no such live document."""
    row = session.documents.get_document(document_id)
    if row is None or row["status"] in ("deleted", "forgotten"):
        return None
    with session.transaction(force_rollback=dry_run):
        chunks = session.documents.remove_document(document_id, "deleted")
        report = _revert_document(
            session, row, reason, actor, dry_run, graph, AuditAction.DOC_DELETE, chunks
        )
    return DeleteReceipt(
        document_id=document_id,
        revert_id=report.revert_id,
        dry_run=dry_run,
        chunks_removed=chunks,
        memories_reverted=report.reverted,
        memories_restored=report.restored,
        memories_kept=report.kept,
        audit_seq=report.audit_seq,
        chain_head=report.chain_head,
    )


def revert_documents(
    session: Session,
    user_id: str,
    criteria: RevertCriteria,
    *,
    reason: str,
    actor: str,
    dry_run: bool,
    graph=None,
) -> RevertReport:
    """POST /scopes/{user_id}/revert with document_ids: the documents are marked
    reverted (their chunks never returned again, not even with as_of) and what their
    chunks taught is undone, under one DOC_REVERT entry. Other criteria narrow it."""
    with session.transaction(force_rollback=dry_run):
        chunks = 0
        for document_id in criteria.document_ids or []:
            row = session.documents.get_document(document_id)
            if row is not None and row["user_id"] == user_id and row["status"] != "forgotten":
                chunks += session.documents.remove_document(document_id, "reverted")
        return revert_sources(
            session,
            user_id,
            criteria,
            reason=reason,
            actor=actor,
            dry_run=dry_run,
            graph=graph,
            summary_action=AuditAction.DOC_REVERT,
            summary_extra={"chunks_removed": chunks},
        )


def _revert_document(session, row, reason, actor, dry_run, graph, action, chunks):
    user_id = row["user_id"]
    criteria = RevertCriteria(document_ids=[row["id"]])
    extra = {"document_id": str(row["id"]), "chunks_removed": chunks}
    if user_id is None:
        # Facts belong to users; a document scoped only to an agent or session taught
        # facts revert_sources can't select by user. Record the delete on its own.
        entry = append_entry(session, action=action, actor=actor, reason=reason, payload=extra)
        return RevertReport(
            revert_id=uuid4(),
            user_id="",
            dry_run=dry_run,
            sources_matched=0,
            reverted=[],
            restored=[],
            kept=[],
            turns_hidden=0,
            reason=reason,
            audit_seq=None if dry_run else entry.seq,
            chain_head=None if dry_run else entry.hash,
        )
    return revert_sources(
        session,
        user_id,
        criteria,
        reason=reason,
        actor=actor,
        dry_run=dry_run,
        graph=graph,
        summary_action=action,
        summary_extra=extra,
    )

"""Imports: bring in what other systems already know about a person (an email thread, a
Notion page, a file) through the normal write path, so every memory it yields is
screened, held for review when it comes from an untrusted source, traced to the exact
message, and can be undone source by source.

A source is imported per version. The same version again is skipped without an LLM
call; a new version (a thread with new messages) extracts only the messages not
imported before. The ids are the caller's and must be opaque: message ids end up in
provenance and audit payloads, which outlive a forget.

Forgetting a user deletes the record of their imports but keeps a hash of each message
id those imports wrote (forgotten_key). A source sent again after the forget (a Gmail
thread with one new reply) skips those messages, so what was erased doesn't come back;
messages the source never sent before are imported as usual.
"""

import hashlib
import re
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field

from memory_layer.audit.chain import AuditAction
from memory_layer.audit.log import append_entry
from memory_layer.connections import DB, checkout
from memory_layer.llm.client import LLMError
from memory_layer.memory.models import AddResult, Message, Scope
from memory_layer.memory.owners import write_window
from memory_layer.memory.revert import RevertCriteria, RevertReport, revert_sources
from memory_layer.memory.write import MemoryWriter
from memory_layer.storage import Session

# A long document is cut into parts of about this size, at paragraph breaks, so each
# part fits the extraction prompt comfortably and facts cite the part they came from.
PART_CHARS = 4_000


class ImportRecord(BaseModel):
    id: UUID
    user_id: str
    source_id: str
    kind: str
    version: str
    message_ids: list[str]
    facts_extracted: int
    imported_at: datetime
    reverted_at: datetime | None


class ImportResult(BaseModel):
    import_id: UUID
    status: Literal["imported", "unchanged", "nothing_new"] = Field(
        description="unchanged: this version was imported before, nothing was done. "
        "nothing_new: a new version, but every message in it was imported before."
    )
    new_messages: int
    forgotten_messages: int = Field(
        default=0,
        description="Messages skipped because they were imported for this user before "
        "the user was forgotten.",
    )
    result: AddResult | None = Field(description="What the write path did; None if skipped.")


def forgotten_key(user_id: str, stored_message_id: str) -> str:
    """What is kept of a forgotten user's imported message: a hash of the user id and
    the message id, to recognise the message if it is sent again."""
    return hashlib.sha256(f"{user_id}\x1f{stored_message_id}".encode()).hexdigest()


def message_id(source_id: str, part: str) -> str:
    """A message's id as stored: the source's id and the message's own, so revert can
    find everything one source taught."""
    return f"{source_id}#{part}"


def document_parts(text: str) -> list[str]:
    """A document cut at paragraph breaks into parts of at most PART_CHARS (a single
    longer paragraph is cut at the limit)."""
    parts: list[str] = []
    current = ""
    for paragraph in re.split(r"\n\s*\n", text.strip()):
        while len(paragraph) > PART_CHARS:
            if current:
                parts.append(current)
                current = ""
            parts.append(paragraph[:PART_CHARS])
            paragraph = paragraph[PART_CHARS:]
        if current and len(current) + 2 + len(paragraph) > PART_CHARS:
            parts.append(current)
            current = ""
        current = f"{current}\n\n{paragraph}" if current else paragraph
    if current.strip():
        parts.append(current)
    return parts


def import_source(
    db: DB,
    writer: MemoryWriter,
    *,
    scope: Scope,
    source_id: str,
    kind: str,
    version: str,
    messages: list[Message],
    observed_at: datetime | None,
    actor: str,
) -> ImportResult:
    """messages: ids are the source's own ("m1", a Gmail message id), prefixed here."""
    with write_window(db):
        return _import_source(
            db,
            writer,
            scope=scope,
            source_id=source_id,
            kind=kind,
            version=version,
            messages=messages,
            observed_at=observed_at,
            actor=actor,
        )


def _import_source(
    db: DB,
    writer: MemoryWriter,
    *,
    scope: Scope,
    source_id: str,
    kind: str,
    version: str,
    messages: list[Message],
    observed_at: datetime | None,
    actor: str,
) -> ImportResult:
    user_id = scope.user_id
    assert user_id is not None  # the route requires one
    stored = [m.model_copy(update={"id": message_id(source_id, m.id)}) for m in messages]
    with checkout(db) as session:
        existing = session.imports.current(user_id, source_id, version)
        if existing is not None:
            return ImportResult(import_id=existing, status="unchanged", new_messages=0, result=None)
        seen = session.imports.imported_message_ids(user_id, source_id)
        unseen = {forgotten_key(user_id, m.id): m for m in stored if m.id not in seen}
        erased = session.imports.forgotten_among(unseen.keys())
    new = [m for key, m in unseen.items() if key not in erased]
    result = writer.add(db, new, scope, actor=actor, observed_at=observed_at) if new else None
    if result is not None and result.failed:
        # Not recorded as imported, so sending this version again extracts these
        # messages again. What was written stays: a retry finds those facts and its
        # turns already stored, from the same message ids, and changes nothing.
        raise LLMError(
            f"{len(result.failed)} facts weren't written ({result.failed[0].error}); "
            "send this version again"
        )
    extracted = result.facts_extracted if result else 0
    with checkout(db) as session, session.transaction():
        import_id = session.imports.insert_version(
            user_id=user_id,
            source_id=source_id,
            kind=kind,
            version=version,
            message_ids=[m.id for m in new],
            facts_extracted=extracted,
        )
        if import_id is None:  # imported at the same moment by another request
            existing = session.imports.current(user_id, source_id, version)
            assert existing is not None
            return ImportResult(import_id=existing, status="unchanged", new_messages=0, result=None)
        append_entry(
            session,
            action=AuditAction.IMPORT,
            actor=actor,
            user_id=user_id,
            reason=f"{kind} import",
            payload={
                "import_id": str(import_id),
                "kind": kind,
                "messages": len(new),
                "forgotten_messages": len(erased),
                "facts_extracted": extracted,
                "memory_ids": [str(c.memory_id) for c in result.changes] if result else [],
            },
        )
    return ImportResult(
        import_id=import_id,
        status="imported" if new else "nothing_new",
        new_messages=len(new),
        forgotten_messages=len(erased),
        result=result,
    )


def list_imports(
    session: Session,
    user_id: str,
    *,
    kind: str | None = None,
    source_id: str | None = None,
    limit: int = 100,
) -> list[ImportRecord]:
    """Newest first, reverted ones included (reverted_at says so)."""
    rows = session.imports.list_imports(user_id, kind=kind, source_id=source_id, limit=limit)
    return [ImportRecord.model_validate(row) for row in rows]


class NothingToRevert(LookupError):
    pass


def revert_imports(
    session: Session,
    user_id: str,
    *,
    source_id: str | None,
    kind: str | None,
    reason: str,
    actor: str,
    dry_run: bool,
    graph=None,
) -> RevertReport:
    """Undo everything one source (every version of it), or every source of one kind,
    taught about the user: the same bulk revert as POST /scopes/{user_id}/revert, by
    the messages these imports wrote."""
    imports = [
        i
        for i in list_imports(session, user_id, kind=kind, source_id=source_id, limit=100_000)
        if i.reverted_at is None
    ]
    ids = sorted({mid for i in imports for mid in i.message_ids})
    if not ids:
        raise NothingToRevert("no imports match")
    with session.transaction():
        report = revert_sources(
            session,
            user_id,
            RevertCriteria(source_message_ids=ids),
            reason=reason,
            actor=actor,
            dry_run=dry_run,
            graph=graph,
        )
        if not dry_run:
            session.imports.mark_reverted([i.id for i in imports])
    return report


def forget_imports(session: Session, user_id: str) -> int:
    """Part of forgetting a user: the record of what was imported goes too, all but a
    hash of each message id (forgotten_key), so importing those messages again skips
    them instead of bringing back what was erased."""
    ids = session.imports.all_message_ids(user_id)
    session.imports.remember_forgotten({forgotten_key(user_id, i) for i in ids})
    return session.imports.forget_user(user_id)

"""explain and history: read-only views that answer "why does the agent believe this?"
and "how did this belief change?". Neither writes to the audit log.

deny: sensitive-data categories the reading key may not see. The route already refuses
a memory carrying one; here, related versions carrying one are left out, and a source
excerpt mentioning one is withheld (an excerpt is the whole message, which can say more
than the fact taken from it)."""

from collections.abc import Collection
from datetime import datetime
from uuid import UUID

from pydantic import BaseModel

from memory_layer.audit.chain import AuditEntry
from memory_layer.audit.log import entries_for, latest_ranking
from memory_layer.memory.models import MemoryRecord, Relation, Source
from memory_layer.memory.scoring import ScoreBreakdown
from memory_layer.memory.sensitive import SensitiveDataPolicy, screen_text
from memory_layer.storage import Session

# Only to find what an excerpt mentions: every category tagged, nothing changed.
_DETECT = SensitiveDataPolicy(payment_card="tag", aadhaar="tag", pan="tag", health="tag")


class RelatedMemory(BaseModel):
    id: UUID
    text: str | None  # None once forgotten
    status: str
    confidence: float
    relation: Relation | None  # how the later of the two memories came from the earlier


class Ranking(BaseModel):
    """The breakdown search recorded the last time it returned this memory."""

    at: datetime
    audit_seq: int
    rank: int
    k: int
    breakdown: ScoreBreakdown


class Explanation(BaseModel):
    memory: MemoryRecord
    created_by: Relation | None
    sources: list[Source]
    previous_version: RelatedMemory | None
    next_versions: list[RelatedMemory]
    conflicts: list[RelatedMemory]
    last_ranking: Ranking | None


# ACCESS entries history includes by default, and at most (GET /memories/{id}/history).
DEFAULT_ACCESSES = 20
MAX_ACCESSES = 500


class History(BaseModel):
    memory_id: UUID
    versions: list[MemoryRecord]
    # Every change, and the newest ACCESS entries (searches that returned it).
    audit: list[AuditEntry]
    # Older ACCESS entries were left out; each version's access_count has the total.
    more_accesses: bool = False


def _visible(memory: MemoryRecord, deny: Collection[str]) -> bool:
    return not set(memory.sensitivity) & set(deny)


def _excerpt_visible(source: Source, deny: Collection[str]) -> Source:
    if not deny or not source.source_excerpt:
        return source
    if screen_text(source.source_excerpt, _DETECT).labels & set(deny):
        return source.model_copy(update={"source_excerpt": None})
    return source


def explain(session: Session, memory_id: UUID, *, deny: Collection[str] = ()) -> Explanation | None:
    memory = session.memories.get_memory(memory_id)
    if memory is None or not _visible(memory, deny):
        return None

    previous = (
        session.memories.get_memory(memory.previous_version_id)
        if memory.previous_version_id
        else None
    )
    if previous is not None and not _visible(previous, deny):
        previous = None
    following = [m for m in session.memories.next_versions(memory_id) if _visible(m, deny)]
    relations = session.memories.created_by([memory_id, *(m.id for m in following)])

    previous_version = _related(previous, relations.get(memory_id)) if previous else None
    next_versions = [_related(m, relations.get(m.id)) for m in following]
    linked = [previous_version, *next_versions] if previous_version else next_versions

    return Explanation(
        memory=memory,
        created_by=relations.get(memory_id),
        sources=[_excerpt_visible(s, deny) for s in session.memories.sources_for(memory_id)],
        previous_version=previous_version,
        next_versions=next_versions,
        conflicts=[m for m in linked if m.relation == Relation.CONTRADICTS],
        last_ranking=_ranking(latest_ranking(session, memory_id), memory_id),
    )


def history(
    session: Session,
    memory_id: UUID,
    *,
    deny: Collection[str] = (),
    accesses: int | None = DEFAULT_ACCESSES,
) -> History | None:
    """A memory's versions and audit entries. A memory that searches return often
    collects an ACCESS entry each time, so only the newest `accesses` are included."""
    versions = [v for v in session.memories.version_chain(memory_id) if _visible(v, deny)]
    if not versions:
        return None
    audit, more = entries_for(session, [v.id for v in versions], accesses=accesses)
    return History(memory_id=memory_id, versions=versions, audit=audit, more_accesses=more)


def _related(memory: MemoryRecord, relation: Relation | None) -> RelatedMemory:
    return RelatedMemory(
        id=memory.id,
        text=memory.text,
        status=memory.status,
        confidence=memory.confidence,
        relation=relation,
    )


def _ranking(entry: AuditEntry | None, memory_id: UUID) -> Ranking | None:
    if entry is None:
        return None
    payload = entry.payload
    # One entry per search lists each memory it returned (migration 0034); entries
    # from before are about one memory, with its score parts at the top level.
    item = next(
        (m for m in payload.get("memories", []) if m.get("memory_id") == str(memory_id)),
        payload,
    )
    return Ranking(
        at=entry.created_at,
        audit_seq=entry.seq,
        rank=item["rank"],
        k=payload["k"],
        breakdown=ScoreBreakdown.model_validate(item),
    )

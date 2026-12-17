"""A profile card per user: a few lines an agent can read at the start of a
conversation, each citing the memories it rests on.

Written by the LLM on request (refresh), never on the read path, so reading a profile
costs one row lookup. The LLM sees only current memories (active or conflicted; no
quarantined, unconfirmed or external-only-unconfirmed facts), and any line citing a
memory it wasn't shown is dropped: a profile can't claim support it doesn't have. When
read, each line says whether all its memories are still current; a line resting on a
memory since replaced, reverted or forgotten is marked stale until the next refresh.
"""

from collections.abc import Collection
from datetime import datetime
from uuid import UUID

from pydantic import BaseModel

from memory_layer.audit.chain import AuditAction
from memory_layer.audit.log import append_entry
from memory_layer.connections import DB, checkout
from memory_layer.llm.client import LLMClient
from memory_layer.memory.models import MemoryFilter, MemoryRecord, ProfileDraft, Scope
from memory_layer.memory.prompts import PROFILE_SYSTEM, PROFILE_VERSION, memories_prompt
from memory_layer.memory.sensitive import SensitiveDataPolicy, screen_text
from memory_layer.storage import Session

# The most recent current memories the LLM reads for a profile.
PROFILE_MEMORY_LIMIT = 200


class ProfileLineOut(BaseModel):
    text: str
    memory_ids: list[UUID]
    stale: bool  # a cited memory is no longer current
    # Sensitive-data labels: the cited memories' plus any found in the line itself.
    sensitivity: list[str] = []


class Profile(BaseModel):
    user_id: str
    version: int
    lines: list[ProfileLineOut]
    model: str
    prompt_version: str
    memories_read: int
    created_at: datetime


def current_memories(session: Session, user_id: str, limit: int) -> list[MemoryRecord]:
    """Current, settled memories, most recent first: what a profile or reflection may
    rest on. Unconfirmed and quarantined facts are left out on purpose."""
    which = MemoryFilter(scope=Scope(user_id=user_id), include_unconfirmed=False)
    return session.memories.listing(which, limit, "created_at")


def refresh_profile(
    db: DB,
    llm: LLMClient,
    user_id: str,
    *,
    actor: str,
    policy: SensitiveDataPolicy | None = None,
    deny: Collection[str] = (),
) -> Profile | None:
    """Write a new profile from the user's current memories. None if they have none.
    db: a session, or a source of pooled ones (none is held during the LLM call).

    Each line is screened like a fact and labelled with its cited memories' labels, so
    a line saying "has diabetes" is hidden from a key that may not read health details.
    """
    policy = policy or SensitiveDataPolicy()
    with checkout(db) as session:
        memories = current_memories(session, user_id, PROFILE_MEMORY_LIMIT)
    if not memories:
        return None
    draft = llm.generate(system=PROFILE_SYSTEM, user=memories_prompt(memories), schema=ProfileDraft)
    shown = {m.id: m for m in memories}
    lines = []
    for line in draft.lines:
        if not (line.memory_ids and set(line.memory_ids) <= shown.keys() and line.text.strip()):
            continue
        found = screen_text(line.text.strip(), policy)
        if found.blocked:
            continue  # counted in lines_dropped
        cited = list(dict.fromkeys(line.memory_ids))
        labels = found.labels.union(*(shown[i].sensitivity for i in cited))
        lines.append(
            {
                "text": found.text,
                "memory_ids": [str(i) for i in cited],
                "sensitivity": sorted(labels),
            }
        )
    with checkout(db) as session, session.transaction():
        version = session.profiles.upsert(
            user_id,
            lines=lines,
            model=llm.model_name,
            prompt_version=PROFILE_VERSION,
            memories_read=len(memories),
        )
        append_entry(
            session,
            action=AuditAction.PROFILE,
            actor=actor,
            user_id=user_id,
            reason="profile refreshed",
            payload={
                "version": version,
                "lines": len(lines),
                "lines_dropped": len(draft.lines) - len(lines),
                "memories_read": len(memories),
                "model": llm.model_name,
                "prompt_version": PROFILE_VERSION,
                # Which memories each line cites, by id: the profile's provenance.
                "cited": [line["memory_ids"] for line in lines],
            },
        )
        return get_profile(session, user_id, deny=deny)


def get_profile(session: Session, user_id: str, *, deny: Collection[str] = ()) -> Profile | None:
    """The profile, without the lines a key may not read (deny: sensitive-data
    categories). Profiles written before labels existed get them from their memories."""
    row = session.profiles.get(user_id)
    if row is None:
        return None
    cited = {UUID(i) for line in row["lines"] for i in line["memory_ids"]}
    current = session.memories.current_among(cited)
    lines = []
    for line in row["lines"]:
        ids = [UUID(i) for i in line["memory_ids"]]
        labels = line.get("sensitivity")
        if labels is None:
            labels = sorted(session.memories.sensitivity_of(ids))
        if set(labels) & set(deny):
            continue
        lines.append(
            ProfileLineOut(
                text=line["text"], memory_ids=ids, stale=not set(ids) <= current, sensitivity=labels
            )
        )
    return Profile(**{**row, "lines": lines})


def delete_profile(session: Session, user_id: str) -> bool:
    return session.profiles.delete(user_id)

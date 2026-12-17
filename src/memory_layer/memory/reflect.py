"""Reflection: observations that follow from several memories together.

"Calls after 6 pm on most weekdays" isn't said in any one conversation; it shows in
several. Reflection asks the LLM for such observations, each citing at least two of the
user's current memories, and stores them as memories of kind 'observation' with trust
'derived'. They go through the usual write path (write policy, then comparison with
existing memories), so reflecting twice reinforces an observation instead of
duplicating it, and a later fact can refine or contradict one.

Each observation's provenance is one DERIVED row per memory it cites (source
"memory:<id>"), so explain shows exactly what it was inferred from. Observations are
never inputs to reflection themselves: no inferences built on inferences.

Run it as a scheduled job, not on the request path:

    uv run python -m memory_layer.reflect --user asha
    uv run python -m memory_layer.reflect --all --since 1d
"""

from uuid import UUID

from pydantic import BaseModel

from memory_layer.audit.chain import AuditAction
from memory_layer.audit.log import append_entry
from memory_layer.connections import DB, checkout
from memory_layer.memory.models import MemoryChange, Reflection, Scope
from memory_layer.memory.profile import current_memories
from memory_layer.memory.prompts import REFLECT_SYSTEM, REFLECT_VERSION, memories_prompt
from memory_layer.memory.write import MemoryWriter

REFLECT_MEMORY_LIMIT = 200
# Inferred, so never as sure as what was said: observations are capped at this.
MAX_OBSERVATION_CONFIDENCE = 0.8


class ReflectionResult(BaseModel):
    user_id: str
    memories_read: int
    proposed: int
    kept: int  # cited at least two memories it was shown
    changes: list[MemoryChange]


def reflect(db: DB, writer: MemoryWriter, user_id: str, *, actor: str) -> ReflectionResult:
    """db: a session, or a source of pooled ones (taken per step, not across the LLM
    call)."""
    with checkout(db) as session:
        current = current_memories(session, user_id, REFLECT_MEMORY_LIMIT * 2)
    memories = [m for m in current if m.kind != "observation"][:REFLECT_MEMORY_LIMIT]
    earlier = [m.text for m in current if m.kind == "observation" and m.text]
    if len(memories) < 2:
        return ReflectionResult(
            user_id=user_id, memories_read=len(memories), proposed=0, kept=0, changes=[]
        )
    result = writer.llm.generate(
        system=REFLECT_SYSTEM, user=memories_prompt(memories, earlier), schema=Reflection
    )
    shown = {m.id for m in memories}
    usable = []
    for observation in result.observations:
        cited: list[UUID] = list(dict.fromkeys(observation.memory_ids))
        if len(cited) >= 2 and set(cited) <= shown and observation.text.strip():
            usable.append((observation, cited))
    changes = writer.add_derived(
        db,
        [
            (o.text.strip(), min(o.confidence, MAX_OBSERVATION_CONFIDENCE), cited)
            for o, cited in usable
        ],
        Scope(user_id=user_id),
        actor=actor,
        prompt_version=REFLECT_VERSION,
    )
    with checkout(db) as session:
        append_entry(
            session,
            action=AuditAction.REFLECT,
            actor=actor,
            user_id=user_id,
            reason="reflection",
            payload={
                "memories_read": len(memories),
                "proposed": len(result.observations),
                "kept": len(usable),
                "memory_ids": [str(c.memory_id) for c in changes],
                "prompt_version": REFLECT_VERSION,
            },
        )
    return ReflectionResult(
        user_id=user_id,
        memories_read=len(memories),
        proposed=len(result.observations),
        kept=len(usable),
        changes=changes,
    )

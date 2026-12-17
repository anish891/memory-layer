"""A user's conversation as memory_layer kept it: the turns, screened, with the memories
each one led to. For consoles and reviewers; agents should use search."""

from collections.abc import Collection

from pydantic import BaseModel, Field

from memory_layer import cursors
from memory_layer.audit.chain import AuditAction
from memory_layer.audit.log import append_entry
from memory_layer.memory.models import TurnRecord
from memory_layer.storage import Session


class TurnMemory(BaseModel):
    id: str
    status: str
    kind: str
    text: str


class ConversationTurn(TurnRecord):
    memories: list[TurnMemory] = Field(
        default_factory=list,
        description="Memories whose provenance cites this message, in the same scope.",
    )


class Conversation(BaseModel):
    user_id: str
    turns: list[ConversationTurn] = Field(description="Oldest first.")
    truncated: bool = Field(description="True if older turns were left out by the limit.")
    withheld: int = Field(
        description="Turns left out because they carry a sensitive-data label this key "
        "may not read."
    )
    next_cursor: str | None = Field(
        default=None, description="Pass as ?cursor= for the older turns, when truncated."
    )


def conversation(
    session: Session,
    user_id: str,
    *,
    actor: str,
    limit: int,
    deny: Collection[str] = (),
    before_seq: int | None = None,
) -> Conversation:
    """The newest `limit` turns of the user that aren't forgotten or reverted, returned
    oldest first, in the order they were kept. Recorded as an ACCESS in the audit log,
    as any read of what a person said is."""
    rows = session.turns.conversation_rows(
        user_id, deny=deny, limit=limit + 1, before_seq=before_seq
    )
    truncated = len(rows) > limit
    rows = rows[:limit]
    # The oldest row of this page (withheld ones included) is where the next one starts.
    next_cursor = cursors.encode(rows[-1]["seq"]) if truncated and rows else None
    for row in rows:
        row.pop("seq")
    shown = [row for row in rows if not row.pop("denied")]
    turns = [ConversationTurn.model_validate(row) for row in reversed(shown)]
    _attach_memories(session, turns, deny)
    if turns:
        append_entry(
            session,
            action=AuditAction.ACCESS,
            actor=actor,
            reason="conversation read",
            user_id=user_id,
            payload={"turn_ids": [str(t.id) for t in turns]},
        )
    return Conversation(
        user_id=user_id,
        turns=turns,
        truncated=truncated,
        withheld=len(rows) - len(shown),
        next_cursor=next_cursor,
    )


def _attach_memories(
    session: Session, turns: list[ConversationTurn], deny: Collection[str]
) -> None:
    """Link each turn to the memories that cite its message id in the same scope.
    Clients may reuse a message id ("m1") across conversations, so the scope must match
    too; within one scope a reused id can still link a memory to both turns."""
    if not turns:
        return
    rows = session.turns.memories_for_turns([t.id for t in turns], deny=deny)
    by_turn = {t.id: t for t in turns}
    for turn_id, memory_id, status, kind, text in rows:
        linked = by_turn[turn_id].memories
        if all(m.id != str(memory_id) for m in linked):
            linked.append(TurnMemory(id=str(memory_id), status=status, kind=kind, text=text))

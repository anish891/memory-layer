"""What an agent should know before a conversation starts.

At the start there's no question yet to search with, and the person is waiting, so
this is one SQL round trip with no LLM and no embedding: their open commitments and
complaints, facts waiting to be confirmed, and their most recent facts.

Prefetching is recorded as one audit entry listing the memories shown, not one per
memory (hash-chained appends are sequential, and one per memory shown, up to 55,
would eat the time budget). It does not touch last_accessed_at: memories shown at every start
would otherwise look recently used forever.
"""

import time
from collections.abc import Collection
from datetime import date, datetime
from uuid import UUID

from pydantic import BaseModel

from memory_layer.audit.chain import AuditAction
from memory_layer.audit.log import append_entry
from memory_layer.storage import Session

# How many of each to return. Open items are what the agent must act on, so they get
# the most room; facts are the most recent few.
LIMITS = {"commitment": 20, "complaint": 20, "to_confirm": 5, "fact": 10}


class PrefetchItem(BaseModel):
    id: UUID
    kind: str
    text: str
    status: str
    trust: str = "user"  # user, agent, external, app or derived; see policy.py
    item_state: str | None
    due_date: date | None
    owed_by: str | None
    created_at: datetime


class Prefetch(BaseModel):
    user_id: str
    open_commitments: list[PrefetchItem]
    open_complaints: list[PrefetchItem]  # complaints and issues
    to_confirm: list[PrefetchItem]  # held until confirmed; worth checking with the person
    recent_facts: list[PrefetchItem]
    took_ms: float


def prefetch(
    session: Session,
    user_id: str,
    *,
    actor: str,
    deny: Collection[str] = (),
    project: str | None = None,
) -> Prefetch:
    """project: only that project's memories and those in no project."""
    started = time.perf_counter()
    rows = session.memories.prefetch_rows(user_id, limits=LIMITS, deny=deny, project=project)

    buckets: dict[str, list[PrefetchItem]] = {name: [] for name in LIMITS}
    for row in rows:
        buckets[row["bucket"]].append(PrefetchItem.model_validate(row))

    if rows:
        append_entry(
            session,
            action=AuditAction.ACCESS,
            actor=actor,
            reason="call-start prefetch",
            user_id=user_id,
            payload={"memory_ids": [str(r["id"]) for r in rows]},
        )
    return Prefetch(
        user_id=user_id,
        open_commitments=buckets["commitment"],
        open_complaints=buckets["complaint"],
        to_confirm=buckets["to_confirm"],
        recent_facts=buckets["fact"],
        took_ms=round((time.perf_counter() - started) * 1000, 2),
    )

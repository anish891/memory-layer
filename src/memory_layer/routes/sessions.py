"""What a session stored with no user id: POST /sessions/{session_id}/forget."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path
from pydantic import BaseModel, Field, field_validator

from memory_layer.db import Caller, DBSession
from memory_layer.memory.forget import SessionForgetReceipt, forget_session
from memory_layer.memory.graph import GraphError, GraphStore
from memory_layer.memory.models import refuse_nul
from memory_layer.routes.memories import MAX_ID_CHARS, get_graph

router = APIRouter(prefix="/sessions", tags=["sessions"])


class SessionForgetRequest(BaseModel):
    reason: str = Field(
        min_length=1,
        max_length=500,
        description="Why, for the audit log (e.g. a ticket number). It is kept forever, "
        "so don't put personal details in it.",
    )
    agent_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=MAX_ID_CHARS,
        description="Only this agent's rows of the session.",
    )

    _no_nul = field_validator("reason", "agent_id", mode="after")(refuse_nul)


@router.post("/{session_id:path}/forget", responses={403: {}})
def forget_session_rows(
    session_id: Annotated[str, Path(min_length=1, max_length=MAX_ID_CHARS)],
    body: SessionForgetRequest,
    caller: Caller,
    session: DBSession,
    graph: Annotated[GraphStore, Depends(get_graph)],
) -> SessionForgetReceipt:
    """Forget what a session stored with no user id (an anonymous chat, a call before
    the caller was identified): its memories, turns, documents and connectors. No
    user's forget reaches those rows; rows of the session that have a user id go with
    that user's. Admin keys only: agent keys are limited to user ids. Returns a receipt
    to keep. Forget a session once it has ended: a write still running can store after."""
    caller.require_admin()
    try:
        return forget_session(
            session,
            session_id,
            reason=body.reason,
            actor=caller.actor(),
            agent_id=body.agent_id,
            graph=graph,
        )
    except GraphError as exc:
        raise HTTPException(
            503, f"nothing was forgotten: the graph is unreachable ({exc})"
        ) from exc

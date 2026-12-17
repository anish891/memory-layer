import json
from collections.abc import Iterator
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from memory_layer import cursors
from memory_layer.db import Caller, DBSession, LLMCaller, OnDemand, charge_expensive
from memory_layer.llm.client import LLMError
from memory_layer.llm.factory import llm_status
from memory_layer.memory.documents import revert_documents
from memory_layer.memory.export import export_user
from memory_layer.memory.forget import ForgetReceipt, forget_user
from memory_layer.memory.graph import GraphError, GraphStore
from memory_layer.memory.prefetch import Prefetch, prefetch
from memory_layer.memory.profile import Profile, get_profile, refresh_profile
from memory_layer.memory.reflect import ReflectionResult, reflect
from memory_layer.memory.revert import RevertCriteria, RevertReport, revert_sources
from memory_layer.memory.turns import Conversation, conversation
from memory_layer.memory.users import UserList, list_users
from memory_layer.memory.write import MemoryWriter
from memory_layer.routes.memories import MAX_ID_CHARS, get_extracting_writer, get_graph

router = APIRouter(prefix="/scopes", tags=["forget"])

# A user id may hold "/" (agent-key prefixes such as "acme/" invite it), sent
# percent-encoded as %2F. Routes match it as a path, so such users can still be read,
# reverted and forgotten; each route's own suffix still ends the match.
UserId = Annotated[str, Path(min_length=1, max_length=MAX_ID_CHARS)]


@router.get("")
def users(
    caller: Caller,
    session: DBSession,
    response: Response,
    contains: Annotated[str | None, Query(max_length=200)] = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    cursor: Annotated[
        str | None,
        Query(max_length=500, description="X-Next-Cursor from the previous page."),
    ] = None,
) -> UserList:
    """Users with current memories, most recently active first, with how many they have
    and how many wait for review. An agent key sees only its own prefix's users. Not
    audited: it returns ids and counts, no memory text. A page that stops at the limit
    says where the next starts (next_cursor, and the X-Next-Cursor header)."""
    after = cursors.decode(cursor, 2)
    before = (cursors.as_time(after[0]), str(after[1])) if after else None
    page = list_users(
        session,
        user_prefix=caller.read_limit(None),
        contains=contains or None,
        limit=limit,
        before=before,
    )
    cursors.send(response, page.next_cursor)
    return page


@router.get("/{user_id:path}/turns")
def turns(
    user_id: UserId,
    caller: Caller,
    session: DBSession,
    response: Response,
    limit: Annotated[int, Query(ge=1, le=1000)] = 200,
    cursor: Annotated[
        str | None,
        Query(max_length=500, description="X-Next-Cursor from the previous page."),
    ] = None,
) -> Conversation:
    """The user's conversation as kept: the newest turns, oldest first, after
    sensitive-data screening, each with the memories its message led to. Forgotten and
    reverted turns are left out, and so are turns with a label the key may not read.
    Audited as an ACCESS."""
    caller.require_user(user_id)
    after = cursors.decode(cursor, 1)
    page = conversation(
        session,
        user_id,
        actor=caller.actor(),
        limit=limit,
        deny=caller.deny_sensitivity,
        before_seq=cursors.as_int(after[0]) if after else None,
    )
    cursors.send(response, page.next_cursor)
    return page


@router.get(
    "/{user_id:path}/export",
    response_class=StreamingResponse,
    responses={
        200: {
            "content": {"application/x-ndjson": {}},
            "description": "JSON Lines: a header, one line per stored row, an end line.",
        },
        403: {},
    },
)
def export(
    user_id: UserId,
    request: Request,
    caller: Caller,
    sessions: OnDemand,
    reason: Annotated[
        str,
        Query(
            min_length=1,
            max_length=500,
            description="Why, for the audit log (e.g. an access-request ticket). Kept "
            "forever, so don't put personal details in it.",
        ),
    ],
) -> StreamingResponse:
    """Everything stored about the user, for an access or portability request: every
    memory version and status, provenance, turns, documents, profiles, import and
    connector records, and the audit entries about them, as JSON Lines ending with an
    "end" line of counts (see memory/export.py). Admin keys only. Audited (EXPORT)
    before the first row is sent."""
    caller.require_admin()
    charge_expensive(request, caller)
    rows = export_user(sessions, user_id, actor=caller.actor(), reason=reason)
    header = next(rows)  # audits now, so a failure is an error response, not a cut stream

    def lines() -> Iterator[str]:
        yield json.dumps(header, ensure_ascii=False) + "\n"
        for row in rows:
            yield json.dumps(row, ensure_ascii=False) + "\n"

    return StreamingResponse(
        lines(),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-store"},
    )


class ForgetRequest(BaseModel):
    reason: str = Field(
        min_length=1,
        max_length=500,
        description="Why, for the audit log (e.g. a ticket number). It is kept forever, "
        "so don't put personal details in it.",
    )


@router.get("/{user_id:path}/prefetch")
def prefetch_user(
    user_id: UserId,
    caller: Caller,
    session: DBSession,
    project: Annotated[
        str | None,
        Query(
            min_length=1,
            max_length=200,
            description="Only this project's memories and those in no project.",
        ),
    ] = None,
) -> Prefetch:
    """What an agent should know at the start of a conversation, without a query:
    open commitments and complaints, facts to confirm, and recent facts."""
    caller.require_user(user_id)
    return prefetch(
        session, user_id, actor=caller.actor(), deny=caller.deny_sensitivity, project=project
    )


@router.post("/{user_id:path}/forget")
def forget(
    user_id: UserId,
    body: ForgetRequest,
    caller: Caller,
    session: DBSession,
    graph: Annotated[GraphStore, Depends(get_graph)],
) -> ForgetReceipt:
    """Erase everything remembered about a user and return a receipt that proves it."""
    try:
        caller.require_user(user_id)
        return forget_user(session, user_id, reason=body.reason, actor=caller.actor(), graph=graph)
    except GraphError as exc:
        raise HTTPException(
            503, f"nothing was forgotten: the graph is unreachable ({exc})"
        ) from exc


class RevertRequest(RevertCriteria):
    reason: str = Field(
        min_length=1,
        max_length=500,
        description="Why, for the audit log (e.g. an incident id). Kept forever.",
    )
    dry_run: bool = Field(
        default=False, description="Report what would change, and change nothing."
    )


@router.post("/{user_id:path}/revert")
def revert(
    user_id: UserId,
    body: RevertRequest,
    caller: Caller,
    session: DBSession,
    graph: Annotated[GraphStore, Depends(get_graph)],
) -> RevertReport:
    """Undo what some sources taught memory_layer about a user (a poisoned document, a
    session, an hour of tool output): their memories stop being believed, the versions
    they replaced come back, and their turns stop being returned. Audited."""
    caller.require_user(user_id)
    criteria = RevertCriteria(**body.model_dump(exclude={"reason", "dry_run"}))
    if criteria.document_ids:
        return revert_documents(
            session,
            user_id,
            criteria,
            reason=body.reason,
            actor=caller.actor(),
            dry_run=body.dry_run,
            graph=graph,
        )
    return revert_sources(
        session,
        user_id,
        criteria,
        reason=body.reason,
        actor=caller.actor(),
        dry_run=body.dry_run,
        graph=graph,
    )


def authorized_user(user_id: UserId, caller: Caller) -> str:
    """Checked before the LLM client is built, so a key without access gets 403."""
    caller.require_user(user_id)
    return user_id


AllowedUser = Annotated[str, Depends(authorized_user)]


@router.get("/{user_id:path}/profile")
def read_profile(user_id: AllowedUser, caller: Caller, session: DBSession) -> Profile:
    """The user's profile card: a few lines, each citing the memories it rests on and
    marked stale if one of them is no longer current. One row read, no LLM. Lines with
    a sensitive-data label the key may not read are left out."""
    profile = get_profile(session, user_id, deny=caller.deny_sensitivity)
    if profile is None:
        raise HTTPException(404, "no profile yet: POST /scopes/{user_id}/profile/refresh")
    return profile


@router.post("/{user_id:path}/profile/refresh")
def refresh(
    user_id: AllowedUser,
    caller: LLMCaller,
    sessions: OnDemand,
    writer: Annotated[MemoryWriter, Depends(get_extracting_writer)],
) -> Profile:
    """Rewrite the profile from the user's current memories (one LLM call)."""
    try:
        profile = refresh_profile(
            sessions,
            writer.llm,
            user_id,
            actor=caller.actor(),
            policy=writer.sensitive_data,
            deny=caller.deny_sensitivity,
        )
    except LLMError as exc:
        raise HTTPException(llm_status(exc), str(exc)) from exc
    if profile is None:
        raise HTTPException(404, "no current memories to build a profile from")
    return profile


@router.post("/{user_id:path}/reflect")
def reflect_on_user(
    user_id: AllowedUser,
    caller: LLMCaller,
    sessions: OnDemand,
    writer: Annotated[MemoryWriter, Depends(get_extracting_writer)],
) -> ReflectionResult:
    """Derive observations that follow from several memories together (one LLM call,
    plus a comparison per observation). Better run as a job: python -m memory_layer.reflect"""
    try:
        return reflect(sessions, writer, user_id, actor=caller.actor())
    except LLMError as exc:
        raise HTTPException(llm_status(exc), str(exc)) from exc

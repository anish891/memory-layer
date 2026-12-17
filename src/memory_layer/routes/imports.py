from typing import Annotated, Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator, model_validator

from memory_layer.db import Caller, DBSession, LLMCaller, OnDemand
from memory_layer.llm.client import LLMError
from memory_layer.llm.factory import llm_status
from memory_layer.memory.graph import GraphStore
from memory_layer.memory.imports import (
    ImportRecord,
    ImportResult,
    NothingToRevert,
    document_parts,
    import_source,
    list_imports,
    revert_imports,
)
from memory_layer.memory.jobs import Job, Workers, enqueue, run_now
from memory_layer.memory.models import Message, Scope, UtcDatetime, refuse_nul
from memory_layer.memory.policy import Trust
from memory_layer.memory.revert import RevertReport
from memory_layer.memory.write import MemoryWriter
from memory_layer.routes.memories import (
    MAX_MESSAGES_PER_ADD,
    MessageIn,
    capped_source,
    check_total_chars,
    get_extracting_writer,
    get_graph,
    trust_ceiling,
)

router = APIRouter(prefix="/imports", tags=["imports"])

MAX_DOCUMENT_CHARS = 200_000
_ID = r"^[A-Za-z0-9][A-Za-z0-9:._/=+-]{0,299}$"
_KIND = r"^[a-z][a-z0-9_-]{0,39}$"


class ImportRequest(BaseModel):
    """One version of one source, as messages (a thread) or as a document."""

    user_id: str = Field(min_length=1, max_length=200, description="Who the source is about.")
    source_id: str = Field(
        pattern=_ID,
        description="Your stable id for the source, e.g. gmail:<account hash>:<thread id>. "
        "Opaque: never an email address or a title, since message ids made from it are "
        "kept in provenance and the audit log.",
    )
    kind: str = Field(pattern=_KIND, description="gmail, notion, drive, file, ...")
    version: str = Field(
        min_length=1,
        max_length=200,
        description="The source's own version (a thread's historyId, a page's edit time, "
        "a content hash). The same version again is skipped.",
    )
    observed_at: UtcDatetime | None = Field(
        default=None,
        description="When the source was written, for messages without a timestamp.",
    )
    messages: list[MessageIn] | None = Field(
        default=None,
        min_length=1,
        max_length=MAX_MESSAGES_PER_ADD,
        description="A thread. Each message needs an id (stable across versions): only "
        "messages not imported before are extracted. role 'user' is the person, "
        "'assistant' your side; set source 'external' for anyone else.",
    )
    document: str | None = Field(
        default=None,
        min_length=1,
        max_length=MAX_DOCUMENT_CHARS,
        description="A document's text. Treated as external: what it teaches is held "
        "unconfirmed until someone confirms it.",
    )

    _no_nul = field_validator("user_id", "version", "document", mode="after")(refuse_nul)

    @model_validator(mode="after")
    def _one_body(self) -> "ImportRequest":
        if (self.messages is None) == (self.document is None):
            raise ValueError("send either messages or document, not both")
        if self.messages is not None and any(m.id is None for m in self.messages):
            raise ValueError("every message needs an id, so a new version can skip it")
        check_total_chars(self.messages)
        return self

    def as_messages(self) -> list[Message]:
        if self.messages is not None:
            return [
                Message(
                    id=m.id or "",
                    role=m.role,
                    content=m.content,
                    timestamp=m.timestamp,
                    source=m.source,
                )
                for m in self.messages
            ]
        return [
            Message(id=f"part{i}", role="document", content=part, source="external")
            for i, part in enumerate(document_parts(self.document or ""), start=1)
        ]


def authorized(body: ImportRequest, caller: Caller) -> ImportRequest:
    """Checked before the LLM client is built, so a key without access gets 403."""
    caller.require_user(body.user_id)
    return body


@router.post("", response_model=ImportResult, responses={202: {"model": Job}})
def import_one(
    body: Annotated[ImportRequest, Depends(authorized)],
    caller: LLMCaller,
    sessions: OnDemand,
    writer: Annotated[MemoryWriter, Depends(get_extracting_writer)],
    ceiling: Annotated[Trust | None, Depends(trust_ceiling)],
    background: BackgroundTasks,
    wait: Annotated[
        bool,
        Query(
            description="false: answer 202 with a job at once and import in the "
            "background (GET /jobs/{id} for the result)."
        ),
    ] = True,
) -> Any:
    """Import one version of a source (an email thread, a page, a file) about a user.
    Goes through the normal write path: screened, reconciled, held for review if
    untrusted, every memory traced to its message. Audited as IMPORT."""
    # A key with a trust ceiling can't import "the user said" above it (SEC-006).
    messages = [
        m.model_copy(update={"source": capped_source(m.role, m.source, ceiling)})
        for m in body.as_messages()
    ]
    if not wait:
        job = enqueue(
            sessions,
            "import",
            user_id=body.user_id,
            actor=caller.actor(),
            request={
                "scope": Scope(user_id=body.user_id).model_dump(mode="json"),
                "source_id": body.source_id,
                "kind": body.kind,
                "version": body.version,
                "messages": [m.model_dump(mode="json") for m in messages],
                "observed_at": body.observed_at.isoformat() if body.observed_at else None,
            },
        )
        background.add_task(run_now, sessions, job.id, Workers(lambda: writer))
        return JSONResponse(job.model_dump(mode="json"), status_code=202)
    try:
        return import_source(
            sessions,
            writer,
            scope=Scope(user_id=body.user_id),
            source_id=body.source_id,
            kind=body.kind,
            version=body.version,
            messages=messages,
            observed_at=body.observed_at,
            actor=caller.actor(),
        )
    except LLMError as exc:
        raise HTTPException(llm_status(exc), str(exc)) from exc


@router.get("")
def imports(
    caller: Caller,
    session: DBSession,
    user_id: Annotated[str, Query(min_length=1)],
    kind: Annotated[str | None, Query(pattern=_KIND)] = None,
    source_id: Annotated[str | None, Query(pattern=_ID)] = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
) -> list[ImportRecord]:
    """What was imported about a user, newest first: ids, versions and counts only."""
    caller.require_user(user_id)
    return list_imports(session, user_id, kind=kind, source_id=source_id, limit=limit)


class ImportRevertRequest(BaseModel):
    user_id: str = Field(min_length=1, max_length=200)
    source_id: str | None = Field(default=None, pattern=_ID)
    kind: str | None = Field(default=None, pattern=_KIND)
    reason: str = Field(min_length=1, max_length=500, description="Kept forever in the audit log.")
    dry_run: bool = True

    @model_validator(mode="after")
    def _something(self) -> "ImportRevertRequest":
        if self.source_id is None and self.kind is None:
            raise ValueError("give source_id, kind or both")
        return self


@router.post("/revert")
def revert(
    body: ImportRevertRequest,
    caller: Caller,
    session: DBSession,
    graph: Annotated[GraphStore, Depends(get_graph)],
) -> RevertReport:
    """Undo everything a source (all its versions), or every source of a kind, taught
    about the user. A dry run unless dry_run is false."""
    caller.require_user(body.user_id)
    try:
        return revert_imports(
            session,
            body.user_id,
            source_id=body.source_id,
            kind=body.kind,
            reason=body.reason,
            actor=caller.actor(),
            dry_run=body.dry_run,
            graph=graph,
        )
    except NothingToRevert as exc:
        raise HTTPException(404, str(exc)) from exc

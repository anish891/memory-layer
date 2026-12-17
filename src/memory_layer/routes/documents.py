"""Documents: POST /documents (text or a file), GET /documents, GET /documents/{id}."""

import json
from collections.abc import Callable
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, ValidationError, field_validator
from starlette.datastructures import UploadFile

from memory_layer import cursors
from memory_layer.auth import Principal
from memory_layer.config import get_settings
from memory_layer.db import Caller, DBSession, LLMCaller, OnDemand
from memory_layer.documents.extract import TooLarge, Unreadable, UnsupportedType
from memory_layer.embeddings import Embedder
from memory_layer.memory.connectors import ConnectorUnavailable, get_connector, require_active
from memory_layer.memory.documents import (
    DeleteReceipt,
    DocumentDetail,
    DocumentIngester,
    DocumentInput,
    DocumentSummary,
    EmptyDocument,
    IngestResult,
    RefusedContent,
    delete_document,
    get_document,
    list_documents,
)
from memory_layer.memory.graph import GraphStore
from memory_layer.memory.jobs import Job, Workers, enqueue, run_now
from memory_layer.memory.models import Scope, UtcDatetime, check_metadata_size, refuse_nul
from memory_layer.memory.write import MemoryWriter
from memory_layer.routes.memories import (
    MAX_ID_CHARS,
    ScopeFields,
    get_embedder,
    get_graph,
    get_memory_writer,
    require_llm,
)

router = APIRouter(prefix="/documents", tags=["documents"])

MAX_TITLE_CHARS = 500
MAX_EXTERNAL_ID_CHARS = 2_000


class DocumentFields(ScopeFields):
    """Everything about a document but its content."""

    external_id: str | None = Field(
        default=None,
        max_length=MAX_EXTERNAL_ID_CHARS,
        description="The source's own id (a canonical URL, a file id). Sending the same "
        "external_id again makes a new version when the content changed. Without one, "
        "the same text in the same scope is recognised by its content.",
    )
    title: str | None = Field(default=None, max_length=MAX_TITLE_CHARS)
    trust: Literal["external", "user"] = Field(
        default="external",
        description="'external' (default): content the agent read, treated as untrusted. "
        "'user' is for a person's own notes and needs an admin key.",
    )
    metadata: dict[str, Any] | None = None
    expires_at: UtcDatetime | None = Field(
        default=None, description="Erased (as by forget) once this passes."
    )
    actor: str | None = Field(default=None, max_length=MAX_ID_CHARS)
    connector_id: UUID | None = Field(
        default=None,
        description="The connector pushing it (POST /connectors). It must be active and "
        "the document must have its scope; the document records it, so disconnecting "
        "with forget can undo everything the connector taught.",
    )
    extract_facts: bool = Field(
        default=True,
        description="Learn facts from the chunks with the LLM: held unconfirmed (external), "
        "each citing its chunk. Needs an LLM configured (503 without one); false to only "
        "store and index the document.",
    )

    _no_nul = field_validator("external_id", "title", "actor", mode="after")(refuse_nul)
    _metadata_size = field_validator("metadata", mode="after")(check_metadata_size)


class TextDocument(DocumentFields):
    text: str = Field(min_length=1, description="The document's text, Markdown or plain.")


def get_document_writer(
    request: Request,
    embedder: Annotated[Embedder, Depends(get_embedder)],
    graph: Annotated[GraphStore, Depends(get_graph)],
) -> Callable[[], MemoryWriter]:
    """How to get the LLM writer, called only when facts are to be extracted: a request
    with extract_facts false needs no LLM configured."""
    return lambda: require_llm(get_memory_writer(request, embedder, graph))


def get_document_ingester(
    embedder: Annotated[Embedder, Depends(get_embedder)],
) -> DocumentIngester:
    return DocumentIngester(embedder, get_settings())


@router.post(
    "",
    response_model=IngestResult,
    responses={202: {"model": Job}, 413: {}, 415: {}, 422: {}, 503: {}},
)
async def add_document(
    request: Request,
    caller: LLMCaller,
    sessions: OnDemand,
    ingester: Annotated[DocumentIngester, Depends(get_document_ingester)],
    make_writer: Annotated[Callable[[], MemoryWriter], Depends(get_document_writer)],
    background: BackgroundTasks,
    wait: Annotated[
        bool,
        Query(
            description="false: answer 202 with a job at once, and ingest in the "
            "background (GET /jobs/{id} for the result). For documents that take long "
            "to read, embed or learn from."
        ),
    ] = True,
) -> Any:
    """Ingest one document: JSON `{"text": ...}`, or a multipart form with a `file`
    (text, Markdown, HTML, PDF or DOCX) and the same fields. Its chunks become
    searchable; instruction-like chunks are quarantined; sensitive values are cut out
    before anything is stored. Takes a pooled connection per step, none while embedding."""
    fields, given, source_type = await _read_body(request)
    scope = fields.scope()
    caller.require_user(scope.user_id)
    if fields.trust == "user":
        caller.require_admin()
    if fields.connector_id is not None:
        source_type = await run_in_threadpool(
            _connector_source, sessions, fields.connector_id, scope, caller, source_type
        )
    # Built before anything is stored: without an LLM the answer is 503, not a document
    # half-learned.
    writer = await run_in_threadpool(make_writer) if fields.extract_facts else None
    if not wait:
        job = await run_in_threadpool(
            enqueue,
            sessions,
            "document",
            user_id=scope.user_id,
            actor=caller.actor(fields.actor),
            request={
                "scope": scope.model_dump(mode="json"),
                "source_type": source_type,
                "external_id": fields.external_id,
                "title": fields.title,
                "trust": fields.trust,
                "metadata": fields.metadata,
                "expires_at": fields.expires_at.isoformat() if fields.expires_at else None,
                "connector_id": str(fields.connector_id) if fields.connector_id else None,
                "extract_facts": fields.extract_facts,
                "text": given.text,
                "content_type": given.content_type,
                "filename": given.filename,
            },
            data=given.data,
        )
        background.add_task(run_now, sessions, job.id, Workers(make_writer, ingester))
        return JSONResponse(job.model_dump(mode="json"), status_code=202)
    try:
        return await run_in_threadpool(
            ingester.ingest,
            sessions,
            scope,
            given,
            source_type=source_type,
            actor=caller.actor(fields.actor),
            external_id=fields.external_id,
            title=fields.title,
            trust=fields.trust,
            metadata=fields.metadata,
            expires_at=fields.expires_at,
            writer=writer,
            connector_id=fields.connector_id,
        )
    except TooLarge as exc:
        raise HTTPException(413, str(exc)) from exc
    except UnsupportedType as exc:
        raise HTTPException(415, str(exc)) from exc
    except (Unreadable, EmptyDocument, RefusedContent) as exc:
        raise HTTPException(422, str(exc)) from exc


def _connector_source(
    sessions: Callable[[], Any],
    connector_id: UUID,
    scope: Scope,
    caller: Principal,
    given: Literal["text", "upload"],
) -> Literal["text", "upload", "url", "gdrive"]:
    """The document's source type, once the connector may push it (404 if the key
    can't see the connector, 409 if it isn't active, 422 for another scope)."""
    with sessions() as session:
        connector = get_connector(session, connector_id)
    if connector is None or not caller.may_touch(connector.user_id):
        raise HTTPException(404, "connector not found")
    try:
        require_active(connector, scope)
    except ConnectorUnavailable as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    source = connector.source_type()
    return given if source == "upload" else source


async def _read_body(
    request: Request,
) -> tuple[DocumentFields, DocumentInput, Literal["text", "upload"]]:
    content_type = request.headers.get("content-type", "")
    try:
        if content_type.startswith("multipart/form-data"):
            # Closing the form closes the upload's temporary file.
            async with request.form() as form:
                upload = form.get("file")
                if not isinstance(upload, UploadFile):
                    raise HTTPException(422, "send the document as a 'file' field")
                values = {k: v for k, v in form.items() if k != "file" and isinstance(v, str)}
                if "metadata" in values:
                    values["metadata"] = json.loads(values["metadata"])
                fields = DocumentFields.model_validate(values)
                limit = get_settings().document_max_bytes
                data = await upload.read(limit + 1)
                given = DocumentInput(
                    data=data, content_type=upload.content_type, filename=upload.filename
                )
            return fields, given, "upload"
        body = TextDocument.model_validate_json(await request.body())
    except ValidationError as exc:
        raise HTTPException(422, exc.errors()[0]["msg"]) from exc
    except json.JSONDecodeError as exc:
        raise HTTPException(422, "metadata must be a JSON object") from exc
    return body, DocumentInput(text=body.text), "text"


class DeleteRequest(BaseModel):
    reason: str = Field(
        min_length=1,
        max_length=500,
        description="Why, for the audit log (e.g. a ticket id). Kept forever.",
    )
    dry_run: bool = Field(default=False, description="Report what would change; change nothing.")


@router.delete("/{document_id}", responses={404: {}})
def remove_document(
    document_id: UUID,
    body: DeleteRequest,
    caller: Caller,
    session: DBSession,
    graph: Annotated[GraphStore, Depends(get_graph)],
) -> DeleteReceipt:
    """Delete a document: its chunks stop being returned, facts it alone taught are
    reverted (what they replaced comes back), facts with other sources stay without it.
    Returns a receipt. Its text is kept for history; forget erases it."""
    row = session.documents.get_document(document_id)
    if row is None or not caller.may_touch(row["user_id"]):
        raise HTTPException(404, "document not found")
    receipt = delete_document(
        session,
        document_id,
        reason=body.reason,
        actor=caller.actor(),
        dry_run=body.dry_run,
        graph=graph,
    )
    if receipt is None:
        raise HTTPException(404, "document not found, or already deleted")
    return receipt


@router.get("")
def documents(
    caller: Caller,
    session: DBSession,
    response: Response,
    user_id: Annotated[str, Query(max_length=MAX_ID_CHARS)],
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    include_forgotten: bool = False,
    cursor: Annotated[
        str | None,
        Query(max_length=500, description="X-Next-Cursor from the previous page."),
    ] = None,
) -> list[DocumentSummary]:
    """The user's documents, most recently changed first, with their latest version,
    chunk counts and how many memories were learned from them. A full page sends
    X-Next-Cursor for the next one."""
    caller.require_user(user_id)
    after = cursors.decode(cursor, 2)
    try:
        before = (cursors.as_time(after[0]), UUID(str(after[1]))) if after else None
    except ValueError:
        raise HTTPException(422, "cursor isn't one this API returned") from None
    page = list_documents(
        session,
        user_id,
        actor=caller.actor(),
        limit=limit,
        include_forgotten=include_forgotten,
        before=before,
    )
    if len(page) == limit:
        cursors.send(response, cursors.encode(page[-1].updated_at, str(page[-1].id)))
    return page


@router.get("/{document_id}", responses={404: {}})
def document(document_id: UUID, caller: Caller, session: DBSession) -> DocumentDetail:
    """A document's versions, its chunks (ids and offsets, never their text) and the
    audit entries that name it. Another key prefix's document answers 404."""
    row = session.documents.get_document(document_id)
    if row is None or not caller.may_touch(row["user_id"]):
        raise HTTPException(404, "document not found")
    detail = get_document(session, document_id, actor=caller.actor(), deny=caller.deny_sensitivity)
    if detail is None:  # removed between the two reads
        raise HTTPException(404, "document not found")
    return detail

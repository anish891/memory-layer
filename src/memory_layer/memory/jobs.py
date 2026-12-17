"""Background jobs: document ingests and imports sent with ?wait=false, and hook saves.

A job is queued with everything it needs (the request; an uploaded file's bytes) and
the audit head at that moment. It is started straight away in the API's background
task, and the worker thread (worker.py) picks up whatever is left: a job queued while
the process stopped, or one whose process died while running it. A job that fails at
the LLM is tried again, up to MAX_ATTEMPTS; anything else fails it at once.

A forget cancels the user's queued jobs and clears their requests; a job already
running for them stops writing (memory/owners.py, the window opening when it was
queued), and ends "cancelled".
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel

from memory_layer.connections import DB, checkout
from memory_layer.llm.client import LLMError
from memory_layer.memory.documents import DocumentIngester, DocumentInput
from memory_layer.memory.imports import import_source
from memory_layer.memory.models import Message, Scope
from memory_layer.memory.owners import UserForgotten, job_window
from memory_layer.memory.write import MemoryWriter

MAX_ATTEMPTS = 3
# A running job not finished after this long is taken to be lost with its process.
STALE_SECONDS = 15 * 60

Kind = Literal["document", "import", "add"]
Status = Literal["queued", "running", "done", "failed", "cancelled"]

log = logging.getLogger(__name__)


class Job(BaseModel):
    id: UUID
    kind: Kind
    status: Status
    user_id: str | None
    attempts: int
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    result: dict[str, Any] | None = None
    error: str | None = None


@dataclass(frozen=True)
class Workers:
    """What jobs run with. writer is called only when a job needs the LLM."""

    writer: Callable[[], MemoryWriter]
    ingester: DocumentIngester | None = None  # only document jobs need it


def enqueue(
    db: DB,
    kind: Kind,
    *,
    user_id: str | None,
    actor: str,
    request: dict[str, Any],
    data: bytes | None = None,
) -> Job:
    with checkout(db) as session, session.transaction():
        head, _ = session.audit.head()
        job_id = session.jobs.insert(
            kind=kind,
            user_id=user_id,
            actor=actor,
            request=request,
            data=data,
            started_seq=head,
        )
        row = session.jobs.get(job_id)
    assert row is not None
    return Job.model_validate(row)


def get_job(db: DB, job_id: UUID) -> Job | None:
    with checkout(db) as session:
        row = session.jobs.get(job_id)
    return Job.model_validate(row) if row else None


def run_now(db: DB, job_id: UUID, workers: Workers) -> Job | None:
    """Run this job, unless another process already took it."""
    return _run_claimed(db, workers, job_id=job_id, waited_seconds=0)


def run_next(db: DB, workers: Workers, *, waited_seconds: float) -> Job | None:
    """Run the oldest job left waiting at least waited_seconds, or a lost one."""
    return _run_claimed(db, workers, job_id=None, waited_seconds=waited_seconds)


def _run_claimed(
    db: DB, workers: Workers, *, job_id: UUID | None, waited_seconds: float
) -> Job | None:
    with checkout(db) as session, session.transaction():
        row = session.jobs.claim(
            job_id=job_id, waited_seconds=waited_seconds, stale_seconds=STALE_SECONDS
        )
    if row is None:
        return None
    status, result, error = "done", None, None
    try:
        with job_window(row["started_seq"]):
            result = _RUNNERS[row["kind"]](db, row, workers)
    except UserForgotten as exc:
        status, error = "cancelled", str(exc)
    except LLMError as exc:
        if row["attempts"] < MAX_ATTEMPTS:
            with checkout(db) as session, session.transaction():
                session.jobs.requeue(row["id"], error=str(exc))
            log.warning(
                "job %s failed at the LLM (attempt %d); queued again", row["id"], row["attempts"]
            )
            return get_job(db, row["id"])
        status, error = "failed", str(exc)
    except Exception as exc:
        log.exception("job %s failed", row["id"])
        status, error = "failed", f"{exc.__class__.__name__}: {exc}"
    with checkout(db) as session, session.transaction():
        session.jobs.finish(row["id"], status=status, result=result, error=error)
    return get_job(db, row["id"])


# --- What each kind does ------------------------------------------------------------------


def _scope(request: dict[str, Any]) -> Scope:
    return Scope.model_validate(request["scope"])


def _messages(request: dict[str, Any]) -> list[Message]:
    return [Message.model_validate(m) for m in request["messages"]]


def _add(db: DB, row: dict[str, Any], workers: Workers) -> dict[str, Any]:
    request = row["request"]
    result = workers.writer().add(
        db,
        _messages(request),
        _scope(request),
        actor=row["actor"],
        observed_at=_when(request.get("observed_at")),
        metadata=request.get("metadata"),
    )
    return result.model_dump(mode="json")


def _import(db: DB, row: dict[str, Any], workers: Workers) -> dict[str, Any]:
    request = row["request"]
    result = import_source(
        db,
        workers.writer(),
        scope=_scope(request),
        source_id=request["source_id"],
        kind=request["kind"],
        version=request["version"],
        messages=_messages(request),
        observed_at=_when(request.get("observed_at")),
        actor=row["actor"],
    )
    return result.model_dump(mode="json")


def _document(db: DB, row: dict[str, Any], workers: Workers) -> dict[str, Any]:
    request = row["request"]
    given = DocumentInput(
        text=request.get("text"),
        data=bytes(row["data"]) if row["data"] is not None else None,
        content_type=request.get("content_type"),
        filename=request.get("filename"),
    )
    if workers.ingester is None:
        raise RuntimeError("a document job needs an ingester")
    result = workers.ingester.ingest(
        db,
        _scope(request),
        given,
        source_type=request["source_type"],
        actor=row["actor"],
        external_id=request.get("external_id"),
        title=request.get("title"),
        trust=request.get("trust", "external"),
        metadata=request.get("metadata"),
        expires_at=_when(request.get("expires_at")),
        writer=workers.writer() if request.get("extract_facts") else None,
        connector_id=UUID(request["connector_id"]) if request.get("connector_id") else None,
    )
    return result.model_dump(mode="json")


def _when(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


_RUNNERS: dict[str, Callable[[DB, dict[str, Any], Workers], dict[str, Any]]] = {
    "add": _add,
    "import": _import,
    "document": _document,
}

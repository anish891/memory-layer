"""GET /metrics: this process's counters in Prometheus' text format (observability.py).
Admin keys only: route names and counts aren't personal, but they show how the service
is used."""

from fastapi import APIRouter
from fastapi.responses import PlainTextResponse

from memory_layer.db import Caller, DBSession
from memory_layer.observability import metrics

router = APIRouter(tags=["health"])


@router.get("/metrics", response_class=PlainTextResponse)
def prometheus(caller: Caller, session: DBSession) -> PlainTextResponse:
    """Requests by route and status and their durations, LLM calls by outcome and
    their durations, facts not written, and the audit log's length. Per process."""
    caller.require_admin()
    seq, _ = session.audit.head()
    gauges: dict[str, tuple[str, float]] = {
        "memory_layer_audit_log_entries": ("Entries in the audit log (its head seq)", seq)
    }
    return PlainTextResponse(
        metrics.render(gauges), media_type="text/plain; version=0.0.4; charset=utf-8"
    )

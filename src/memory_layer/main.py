import logging
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse

from memory_layer import __version__
from memory_layer.config import get_settings
from memory_layer.memory.owners import UserForgotten
from memory_layer.middleware import LLMDeadline, RequestLimits, RequestWrites
from memory_layer.observability import RequestContext, configure_logging
from memory_layer.ratelimit import RateLimits
from memory_layer.routes import (
    audit,
    connectors,
    console,
    documents,
    health,
    hooks,
    imports,
    inspector,
    jobs,
    mcp,
    memories,
    metrics,
    scopes,
    sessions,
)
from memory_layer.storage import Storage, open_storage


def warm_models(app: FastAPI) -> None:
    """Load the embedding model now, not on the first search (OPS-005)."""
    from memory_layer.routes.memories import app_embedder

    app.state.model_state = "loading"
    try:
        app_embedder(app).embed(["warm up"])
        app.state.model_state = "ok"
    except Exception:
        app.state.model_state = "failed"
        logging.getLogger(__name__).exception("embedding model didn't load at start")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    if get_settings().warm_models:
        warm = threading.Thread(target=warm_models, args=(app,), name="memory-layer-warm")
        warm.daemon = True
        warm.start()
    worker = None
    if get_settings().job_worker:
        from memory_layer.worker import JobWorker

        worker = JobWorker(app, expire_seconds=get_settings().expire_every_minutes * 60)
        worker.start()
    try:
        async with mcp.lifespan(app):
            yield
    finally:
        if worker is not None:
            worker.stop()
    app.state.storage.close()
    graph = getattr(app.state, "graph", None)
    if graph is not None and hasattr(graph, "close"):
        graph.close()


def create_app(storage: Storage | None = None) -> FastAPI:
    settings = get_settings()
    docs = (
        settings.api_docs if settings.api_docs is not None else settings.environment != "production"
    )
    app = FastAPI(
        title="memory_layer",
        version=__version__,
        description="Auditable memory layer for AI agents.",
        lifespan=lifespan,
        docs_url="/docs" if docs else None,
        redoc_url="/redoc" if docs else None,
    )

    @app.get("/robots.txt", include_in_schema=False)
    def robots() -> PlainTextResponse:
        # The console, inspector and API aren't for search engines (SEO-007).
        return PlainTextResponse("User-agent: *\nDisallow: /\n")

    configure_logging(settings.log_level, settings.log_format)
    app.state.storage = storage = storage or open_storage(settings)
    app.state.rate_limits = RateLimits.per_minute(
        settings.rate_limit_per_minute,
        settings.llm_rate_limit_per_minute,
        settings.auth_failures_per_minute,
    )
    app.add_middleware(RequestLimits, max_body_bytes=settings.max_request_bytes)
    app.add_middleware(LLMDeadline, seconds=settings.llm_request_budget_seconds)
    app.add_middleware(RequestWrites)
    # Added last, so outermost: its request id is on every other log line.
    app.add_middleware(RequestContext)
    app.state.llm_slots = (
        threading.BoundedSemaphore(settings.llm_max_concurrent_requests)
        if settings.llm_max_concurrent_requests
        else None
    )
    for error in storage.busy_errors:
        app.add_exception_handler(error, _database_busy)
    for error in storage.value_errors:
        app.add_exception_handler(error, _unstorable_value)
    app.add_exception_handler(UserForgotten, _forgotten_meanwhile)
    app.include_router(health.router)
    app.include_router(metrics.router)
    app.include_router(memories.router)
    app.include_router(scopes.router)
    app.include_router(sessions.router)
    app.include_router(imports.router)
    app.include_router(jobs.router)
    app.include_router(documents.router)
    app.include_router(connectors.router)
    app.include_router(audit.router)
    app.include_router(hooks.router)
    app.include_router(inspector.router)
    app.include_router(console.router)
    if settings.mcp_http_enabled:
        mcp.install(app)
    return app


async def _database_busy(request: Request, exc: Exception) -> JSONResponse:
    """Every pooled connection is in use (adds hold one while the LLM works). That is
    an overload, not a server bug: 503 tells clients to retry instead of giving up."""
    return JSONResponse(
        {"detail": "database busy: no free connection; retry shortly"},
        status_code=503,
        headers={"Retry-After": "5"},
    )


_log = logging.getLogger(__name__)


async def _forgotten_meanwhile(request: Request, exc: Exception) -> JSONResponse:
    """A forget of this user committed while the request was writing for them: what it
    hadn't written yet was dropped (memory/owners.py)."""
    return JSONResponse({"detail": str(exc)}, status_code=409)


async def _unstorable_value(request: Request, exc: Exception) -> JSONResponse:
    """The database refused a value the request carried: a NUL character in text, or a
    number outside its range. The client's input, so 422, not a server error."""
    _log.warning("refused a value the database can't hold: %s", exc)
    return JSONResponse(
        {
            "detail": "a value in the request can't be stored: text may not contain NUL "
            "characters, and numbers must fit in 64 bits"
        },
        status_code=422,
    )


app = create_app()

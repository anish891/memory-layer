from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel

from memory_layer import __version__
from memory_layer.config import Settings, get_settings

router = APIRouter(tags=["health"])


class HealthResponse(BaseModel):
    status: Literal["ok"]
    version: str
    graph_enabled: bool


ModelState = Literal["ok", "loading", "failed", "not loaded"]


class ReadinessResponse(BaseModel):
    status: Literal["ok", "unavailable"]
    database: Literal["ok", "unreachable", "not migrated", "embedding model changed"]
    # The embedding model (OPS-005). Not a reason for 503: a search can still load it,
    # and a first download can take longer than an orchestrator waits.
    model: ModelState = "not loaded"


@router.get("/health")
def health(settings: Annotated[Settings, Depends(get_settings)]) -> HealthResponse:
    """Liveness: the process is up. Doesn't touch the database."""
    return HealthResponse(status="ok", version=__version__, graph_enabled=settings.graph_enabled)


@router.get("/health/ready", responses={503: {"model": ReadinessResponse}})
def ready(request: Request, response: Response) -> ReadinessResponse:
    """Readiness: the database is reachable and every shipped migration is applied
    (503 otherwise). Also reports whether the embedding model is loaded yet."""
    model: ModelState = getattr(request.app.state, "model_state", "not loaded")
    database = request.app.state.storage.readiness(get_settings().embedding_model)
    if database != "ok":
        response.status_code = 503
        return ReadinessResponse(status="unavailable", database=database, model=model)
    return ReadinessResponse(status="ok", database="ok", model=model)

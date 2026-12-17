"""GET /jobs/{id}: how a background job (memory/jobs.py) is going, and its result."""

from uuid import UUID

from fastapi import APIRouter, HTTPException

from memory_layer.db import Caller, OnDemand
from memory_layer.memory.jobs import Job, get_job

router = APIRouter(prefix="/jobs", tags=["jobs"])


@router.get("/{job_id}", responses={404: {}})
def job(job_id: UUID, caller: Caller, sessions: OnDemand) -> Job:
    """queued, running, done (with the result the request would have returned),
    failed (with the error) or cancelled (its user was forgotten). A job for a user
    the key may not touch answers 404."""
    found = get_job(sessions, job_id)
    if found is None or not caller.may_touch(found.user_id):
        raise HTTPException(404, "job not found")
    return found

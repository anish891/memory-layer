"""A time budget for the LLM work one request may do.

One LLM call is bounded by its HTTP timeout, but its retries (waiting out throttling,
dropped connections) and the number of calls a request makes (an add: one extraction
plus one comparison per fact; a document: one per few chunks) were not, so a request
could hold a worker thread for many minutes while the provider was slow. The API sets
a deadline for each request (middleware.LLMDeadline, MEMORY_LAYER_LLM_REQUEST_BUDGET_
SECONDS); every LLM call checks it first, no retry waits past it, and an HTTP call's
timeout is cut to what is left. Past it, LLMBudgetExceeded (an LLMError) ends the work
the way any LLM failure does: an add keeps the facts already written and reports the
rest as failed, a document leaves its unread chunks for the next send.

Code that runs outside a request (scripts, the evaluation) has no deadline.
"""

import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from memory_layer.llm.client import LLMError

_deadline: ContextVar[float | None] = ContextVar("llm_deadline", default=None)


class LLMBudgetExceeded(LLMError):
    """The request's time for LLM work is used up."""


@contextmanager
def llm_deadline(seconds: float | None) -> Iterator[None]:
    """LLM work inside the block must finish within seconds (None or 0: no limit)."""
    token = _deadline.set(time.monotonic() + seconds if seconds else None)
    try:
        yield
    finally:
        _deadline.reset(token)


def remaining() -> float | None:
    """Seconds left for LLM work, or None without a deadline."""
    deadline = _deadline.get()
    return None if deadline is None else deadline - time.monotonic()


def check() -> None:
    """LLMBudgetExceeded if no time is left."""
    left = remaining()
    if left is not None and left <= 0:
        raise LLMBudgetExceeded(
            "this request's time for LLM work is used up "
            "(MEMORY_LAYER_LLM_REQUEST_BUDGET_SECONDS); what wasn't done can be sent again"
        )


def may_wait(seconds: float) -> bool:
    """Whether a retry may wait this long and still have time left to try again."""
    left = remaining()
    return left is None or seconds < left


def timeout(default: float) -> float:
    """An HTTP timeout: the default, or less if less time is left."""
    left = remaining()
    return default if left is None else max(0.001, min(default, left))

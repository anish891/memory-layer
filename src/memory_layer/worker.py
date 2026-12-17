"""Runs background jobs the API didn't get to: a job queued just before the process
stopped, or one whose process died while running it (memory/jobs.py). Every job is
first tried straight away, in the request's own background task; this thread checks
every few seconds for anything left waiting longer than that.

The same thread runs expiry and retention (memory/retention.py) every
MEMORY_LAYER_EXPIRE_EVERY_MINUTES, first a minute after it starts.

It starts with the API (MEMORY_LAYER_JOB_WORKER, on by default). Run as a process of its
own instead with `python -m memory_layer.worker`.
"""

import logging
import threading
import time

from memory_layer.config import get_settings
from memory_layer.memory.documents import DocumentIngester
from memory_layer.memory.jobs import Workers, run_next
from memory_layer.memory.retention import run_expiry

log = logging.getLogger(__name__)

POLL_SECONDS = 5.0
# Left alone this long, a queued job is the worker's: its own request didn't start it.
WAITED_SECONDS = 30.0
# The first expiry run waits this long, so a restart loop doesn't run it every time.
FIRST_EXPIRY_SECONDS = 60.0


def app_workers(app) -> Workers:
    from memory_layer.routes.memories import app_embedder, app_graph, app_memory_writer

    embedder = app_embedder(app)
    return Workers(
        writer=lambda: app_memory_writer(app, embedder, app_graph(app)),
        ingester=DocumentIngester(embedder, get_settings()),
    )


def expire_now(app) -> None:
    from memory_layer.routes.memories import app_graph

    with app.state.storage.session() as session:
        run = run_expiry(session, settings=get_settings(), graph=app_graph(app), actor="expiry-job")
    if run.memories or run.documents or run.turns:
        log.info("expiry: %s", run.summary())


class JobWorker:
    def __init__(
        self,
        app,
        *,
        poll_seconds: float = POLL_SECONDS,
        expire_seconds: float | None = None,
        first_expiry_seconds: float = FIRST_EXPIRY_SECONDS,
    ) -> None:
        """expire_seconds: how often to run expiry (None or 0: never)."""
        self._app = app
        self._poll = poll_seconds
        self._expire_every = expire_seconds or None
        self._next_expiry = time.monotonic() + first_expiry_seconds
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="memory-layer-jobs", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=30)

    def _expire_if_due(self) -> None:
        if self._expire_every is None or time.monotonic() < self._next_expiry:
            return
        self._next_expiry = time.monotonic() + self._expire_every
        try:
            expire_now(self._app)
        except Exception:
            log.exception("expiry failed; trying again in %.0f s", self._expire_every)

    def _loop(self) -> None:
        while not self._stop.is_set():
            self._expire_if_due()
            try:
                ran = run_next(
                    self._app.state.storage.session,
                    app_workers(self._app),
                    waited_seconds=WAITED_SECONDS,
                )
            except Exception:
                log.exception("job worker: poll failed")
                ran = None
            if ran is None:
                self._stop.wait(self._poll)


def main() -> None:
    """A worker on its own, for when the API runs with MEMORY_LAYER_JOB_WORKER=false."""
    from memory_layer.main import app
    from memory_layer.observability import configure_logging

    settings = get_settings()
    configure_logging(settings.log_level, settings.log_format)
    worker = JobWorker(app, expire_seconds=settings.expire_every_minutes * 60)
    worker.start()
    log.info("job worker running")
    try:
        worker._thread.join()
    except KeyboardInterrupt:
        worker.stop()


if __name__ == "__main__":
    main()

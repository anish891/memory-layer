"""CPU for the local models (embeddings.py, rerank.py).

torch gives each call a thread per visible core, and requests run on many threads at
once (up to 40), so concurrent embedding and reranking oversubscribe the CPU: each call
slows the others, and a container with a CPU quota sees the host's cores. Here each
call uses MEMORY_LAYER_MODEL_THREADS threads (2), and at most
MEMORY_LAYER_MODEL_CONCURRENCY calls (default: cores / threads) run at once; the rest
wait their turn instead of thrashing.
"""

import logging
import os
import threading
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager

from memory_layer.config import get_settings

_setup = threading.Lock()
_threads_pinned = False


class Slots:
    """At most `size` holders at once, served in the order they asked. A semaphore
    lets a newcomer take a slot ahead of one already waiting, which leaves a few calls
    waiting far longer than the rest."""

    def __init__(self, size: int) -> None:
        self._lock = threading.Lock()
        self._free = size
        self._waiting: deque[threading.Event] = deque()

    def acquire(self) -> None:
        with self._lock:
            if self._free and not self._waiting:
                self._free -= 1
                return
            turn = threading.Event()
            self._waiting.append(turn)
        turn.wait()  # release() hands this slot straight to us

    def release(self) -> None:
        with self._lock:
            if self._waiting:
                self._waiting.popleft().set()
            else:
                self._free += 1

    def __enter__(self) -> None:
        self.acquire()

    def __exit__(self, *exc: object) -> None:
        self.release()


_slots: Slots | None = None


# The Hugging Face revision (commit) each model we name is loaded at, unless a setting
# gives another (AI-012): the files can't change under a running deployment, whether the
# repository is updated or tampered with. A model not listed loads its latest revision
# unless MEMORY_LAYER_EMBEDDING_REVISION / MEMORY_LAYER_RERANK_REVISION says otherwise.
PINNED_REVISIONS = {
    "BAAI/bge-small-en-v1.5": "5c38ec7c405ec4b44b94cc5a9bb96e735b38267a",
    "cross-encoder/ms-marco-MiniLM-L-6-v2": "233902d25c440f23af6f7d6e94d2946bac0bee0a",
}


def cached_first[Model](load: Callable[[bool], Model], name: str) -> Model:
    """load(local_files_only) from the local copy first; download only if it isn't there.

    A load that may reach the network asks Hugging Face about every file even when all
    are cached: three requests a start, and with no network about 70 seconds of retries
    before it falls back to the cache. A pinned revision's files don't change, so the
    cache is the answer whenever it has them."""
    try:
        return load(True)
    except OSError:  # not cached yet (or only another revision is)
        logging.getLogger(__name__).info("model %s isn't cached: downloading it", name)
        return load(False)


def revision_for(model: str, configured: str | None) -> str | None:
    return configured or PINNED_REVISIONS.get(model)


def cores() -> int:
    """Cores this process may run on (its affinity, where the OS says)."""
    affinity = getattr(os, "sched_getaffinity", None)
    return len(affinity(0)) if affinity else (os.cpu_count() or 1)


def concurrency(threads: int, configured: int | None) -> int:
    return configured if configured is not None else max(1, cores() // threads)


def pin_threads() -> None:
    """Set torch's intra-op threads, once per process: before the first model loads."""
    global _threads_pinned
    with _setup:
        if _threads_pinned:
            return
        import torch

        torch.set_num_threads(get_settings().model_threads)
        _threads_pinned = True


@contextmanager
def model_call() -> Iterator[None]:
    """Hold one of the process's model slots for the length of a model call."""
    global _slots
    with _setup:
        if _slots is None:
            settings = get_settings()
            _slots = Slots(concurrency(settings.model_threads, settings.model_concurrency))
        slots = _slots
    with slots:
        yield

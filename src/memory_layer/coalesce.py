"""Doing concurrent requests' work together (search throughput).

Two costs of a search are paid per call, not per item: a small embedding model's
forward pass (mostly Python overhead that holds the GIL) and an audit append (one
global lock and one commit). Under load, many searches wait on each at once. A
Coalescer lets the first caller that finds nobody working run every waiting caller's
item in one call, and hands the work on when its own item is done, so no one request
serves the queue for long.
"""

import threading
from collections.abc import Callable
from concurrent.futures import Future


class Coalescer[Item, Result]:
    """run(item, execute) returns execute's result for item. execute takes a batch of
    items (this caller's and others' that queued meanwhile, oldest first) and returns
    one result per item. If it raises, every caller in that batch gets the error.

    size and max_size bound a batch (by texts, say); a single item over max_size still
    runs, alone."""

    def __init__(self, *, max_size: int, size: Callable[[Item], int] = lambda _: 1) -> None:
        self._max_size = max_size
        self._size = size
        self._changed = threading.Condition()
        self._waiting: list[tuple[Item, Future[Result]]] = []
        self._leading = False

    def run(self, item: Item, execute: Callable[[list[Item]], list[Result]]) -> Result:
        mine: Future[Result] = Future()
        with self._changed:
            self._waiting.append((item, mine))
            while not mine.done():
                if not self._leading:
                    self._leading = True
                    break
                self._changed.wait()
            else:
                return mine.result()
        try:
            while not mine.done():
                self._run_batch(execute)
        finally:
            with self._changed:
                self._leading = False
                self._changed.notify_all()  # a waiting caller takes over, or returns
        return mine.result()

    def _run_batch(self, execute: Callable[[list[Item]], list[Result]]) -> None:
        with self._changed:
            batch: list[tuple[Item, Future[Result]]] = []
            size = 0
            while self._waiting:
                cost = self._size(self._waiting[0][0])
                if batch and size + cost > self._max_size:
                    break
                batch.append(self._waiting.pop(0))
                size += cost
        try:
            results = execute([item for item, _ in batch])
            if len(results) != len(batch):
                raise RuntimeError(f"{len(results)} results for {len(batch)} items")
        except BaseException as exc:
            for _, future in batch:
                future.set_exception(exc)
        else:
            for (_, future), result in zip(batch, results, strict=True):
                future.set_result(result)
        with self._changed:
            self._changed.notify_all()

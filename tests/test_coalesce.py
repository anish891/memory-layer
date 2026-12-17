"""The batching that lets concurrent searches share one embedding call and one audit
append (search throughput): each caller gets its own result, errors reach the batch that
failed, and no caller is left waiting."""

import threading
import time

import pytest

from memory_layer.coalesce import Coalescer


def test_a_lone_caller_runs_its_own_item():
    calls = []
    out = Coalescer[int, int](max_size=10).run(
        3, lambda items: calls.append(items) or [i * 2 for i in items]
    )
    assert out == 6 and calls == [[3]]


def test_concurrent_callers_share_batches_and_each_gets_its_result():
    coalescer = Coalescer[int, int](max_size=8)
    batches: list[list[int]] = []
    gate = threading.Event()

    def execute(items):
        gate.wait(1)  # the first batch is slow, so the rest queue behind it
        batches.append(items)
        return [i * 10 for i in items]

    results: dict[int, int] = {}

    def call(i):
        results[i] = coalescer.run(i, execute)

    threads = [threading.Thread(target=call, args=(i,)) for i in range(40)]
    for t in threads:
        t.start()
    time.sleep(0.05)
    gate.set()
    for t in threads:
        t.join(5)
    assert results == {i: i * 10 for i in range(40)}
    assert sorted(i for batch in batches for i in batch) == list(range(40)), "each item once"
    assert len(batches) < 40, "callers that queued were batched"
    assert max(len(b) for b in batches) <= 8


def test_a_failure_reaches_every_caller_in_that_batch_and_only_them():
    coalescer = Coalescer[int, int](max_size=100)

    def execute(items):
        if 13 in items:
            raise ValueError("bad batch")
        return items

    assert coalescer.run(1, execute) == 1
    with pytest.raises(ValueError, match="bad batch"):
        coalescer.run(13, execute)
    assert coalescer.run(2, execute) == 2, "the next caller isn't stuck"


def test_a_wrong_number_of_results_is_an_error_not_a_hang():
    with pytest.raises(RuntimeError, match="0 results for 1 items"):
        Coalescer[int, int](max_size=5).run(1, lambda items: [])


def test_an_item_bigger_than_the_cap_still_runs():
    coalescer = Coalescer[list[str], int](max_size=2, size=len)
    assert coalescer.run(["a", "b", "c"], lambda items: [len(i) for i in items]) == 3


def test_the_embedder_batches_small_calls_and_not_big_ones():
    from memory_layer.embeddings import COALESCE_UP_TO, SentenceTransformerEmbedder

    embedder = SentenceTransformerEmbedder("unused")
    seen: list[int] = []

    class Model:
        def encode(self, texts, normalize_embeddings):
            import numpy as np

            seen.append(len(texts))
            return np.ones((len(texts), 384), dtype="float32")

    embedder._model = Model()  # type: ignore[assignment]
    assert embedder.embed(["q"]).shape == (1, 384)
    assert embedder.embed(["x"] * (COALESCE_UP_TO + 5)).shape == (COALESCE_UP_TO + 5, 384)
    assert seen == [1, COALESCE_UP_TO + 5]

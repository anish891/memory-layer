"""CPU for the local models (model_cpu.py): calls queue instead of oversubscribing."""

import threading
import time

import numpy as np
import pytest

from memory_layer import model_cpu
from memory_layer.config import Settings
from memory_layer.embeddings import EMBEDDING_DIM, SentenceTransformerEmbedder
from memory_layer.rerank import CrossEncoderReranker


@pytest.fixture
def fresh(monkeypatch):
    """A process with no slots yet, reading these settings."""

    def use(**settings):
        monkeypatch.setattr(model_cpu, "_slots", None)
        monkeypatch.setattr(model_cpu, "get_settings", lambda: Settings(_env_file=None, **settings))

    return use


def test_no_more_model_calls_run_at_once_than_the_limit(fresh):
    fresh(model_concurrency=2)
    running, most = 0, 0
    lock = threading.Lock()

    def call():
        nonlocal running, most
        with model_cpu.model_call():
            with lock:
                running += 1
                most = max(most, running)
            time.sleep(0.05)
            with lock:
                running -= 1

    threads = [threading.Thread(target=call) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert most == 2


def test_the_default_limit_shares_the_cores_between_calls(monkeypatch):
    monkeypatch.setattr(model_cpu, "cores", lambda: 8)
    assert model_cpu.concurrency(threads=2, configured=None) == 4
    assert model_cpu.concurrency(threads=16, configured=None) == 1
    assert model_cpu.concurrency(threads=2, configured=3) == 3


def test_torch_uses_the_configured_threads(fresh, monkeypatch):
    torch = pytest.importorskip("torch")
    before = torch.get_num_threads()
    fresh(model_threads=1)
    monkeypatch.setattr(model_cpu, "_threads_pinned", False)
    try:
        model_cpu.pin_threads()
        assert torch.get_num_threads() == 1
    finally:
        torch.set_num_threads(before)


class Recording:
    """Stands in for model_call: records whether a model ran inside a slot."""

    def __init__(self):
        self.inside = False
        self.seen: list[bool] = []

    def __call__(self):
        recording = self

        class Slot:
            def __enter__(self):
                recording.inside = True

            def __exit__(self, *exc):
                recording.inside = False

        return Slot()


def test_embedding_and_reranking_each_hold_a_slot(monkeypatch):
    slot = Recording()
    monkeypatch.setattr("memory_layer.embeddings.model_call", slot)
    monkeypatch.setattr("memory_layer.rerank.model_call", slot)

    class Model:
        def encode(self, texts, normalize_embeddings):
            slot.seen.append(slot.inside)
            return np.zeros((len(texts), EMBEDDING_DIM), dtype=np.float32)

        def predict(self, pairs, batch_size):
            slot.seen.append(slot.inside)
            return [0.5 for _ in pairs]

    embedder = SentenceTransformerEmbedder("unused")
    setattr(embedder, "_model", Model())  # noqa: B010  (a private field, on purpose)
    reranker = CrossEncoderReranker("unused")
    setattr(reranker, "_model", Model())  # noqa: B010

    embedder.embed(["tea"])
    reranker.score("tea", ["User likes tea."])

    assert slot.seen == [True, True]


def test_waiting_calls_are_served_in_the_order_they_asked():
    slots = model_cpu.Slots(1)
    slots.acquire()  # the one slot is taken; everyone after this waits
    served: list[int] = []
    lock = threading.Lock()

    def wait_then_record(n: int) -> None:
        with slots, lock:
            served.append(n)

    threads = []
    for n in range(5):
        thread = threading.Thread(target=wait_then_record, args=(n,))
        thread.start()
        threads.append(thread)
        while len(slots._waiting) < n + 1:  # it has joined the queue
            time.sleep(0.001)
    slots.release()
    for thread in threads:
        thread.join()

    assert served == [0, 1, 2, 3, 4]


def test_a_cached_model_loads_without_asking_the_network():
    from memory_layer.model_cpu import cached_first

    calls = []

    def load(local):
        calls.append(local)
        return "model"

    assert cached_first(load, "m") == "model"
    assert calls == [True], "the cache is enough: no second, network-allowed load"


def test_a_model_not_cached_yet_is_downloaded():
    from memory_layer.model_cpu import cached_first

    calls = []

    def load(local):
        calls.append(local)
        if local:
            raise OSError("couldn't find them in the cached files")
        return "downloaded"

    assert cached_first(load, "m") == "downloaded"
    assert calls == [True, False]


def test_other_load_errors_are_not_retried_online():
    import pytest

    from memory_layer.model_cpu import cached_first

    calls = []

    def load(local):
        calls.append(local)
        raise ValueError("makes 768-dim vectors")

    with pytest.raises(ValueError):
        cached_first(load, "m")
    assert calls == [True]


def test_both_loaders_ask_for_the_cache_first(monkeypatch):
    import sentence_transformers

    from memory_layer.embeddings import SentenceTransformerEmbedder
    from memory_layer.rerank import CrossEncoderReranker

    seen = []

    class Fake:
        def __init__(self, name, **kwargs):
            seen.append((name, kwargs.get("local_files_only"), kwargs.get("revision")))

        def get_embedding_dimension(self):
            return 384

    monkeypatch.setattr(sentence_transformers, "SentenceTransformer", Fake)
    monkeypatch.setattr(sentence_transformers, "CrossEncoder", Fake)
    SentenceTransformerEmbedder("BAAI/bge-small-en-v1.5")._load()
    CrossEncoderReranker("cross-encoder/x", revision="abc")._load()
    assert [(name, local) for name, local, _ in seen] == [
        ("BAAI/bge-small-en-v1.5", True),
        ("cross-encoder/x", True),
    ]
    assert all(revision for _, _, revision in seen), "loaded at a pinned revision"

"""Optional second-stage ranking with a cross-encoder.

The ranking formula scores the query and each memory separately (embeddings, word
overlap). A cross-encoder reads the query and the memory together, which judges
relevance better but costs a model call per pair, so it only re-scores the best
candidates the formula found. Off unless MEMORY_LAYER_RERANK_MODEL names a model.
"""

import logging
import threading
import time
from typing import Protocol

from memory_layer.config import Settings
from memory_layer.model_cpu import cached_first, model_call, pin_threads, revision_for

log = logging.getLogger(__name__)

# After the model fails to load, searches use the formula alone for this long before
# loading is tried again: not a download attempt on every search, under the lock.
RETRY_LOAD_SECONDS = 300.0


class Reranker(Protocol):
    def score(self, query: str, texts: list[str]) -> list[float] | None:
        """How relevant each text is to the query, each in 0..1, in the same order.
        None when the model isn't available: the caller ranks without it."""
        ...


class CrossEncoderReranker:
    """A local sentence-transformers cross-encoder. Like the embedder, the model
    downloads once and loads on first use, so starting the API stays fast."""

    def __init__(self, model_name: str, revision: str | None = None) -> None:
        self._model_name = model_name
        self._revision = revision_for(model_name, revision)
        self._model = None
        self._loading = threading.Lock()  # requests arrive on several threads
        self._failed_until = 0.0

    def score(self, query: str, texts: list[str]) -> list[float] | None:
        if not texts:
            return []
        model = self._load()
        if model is None:
            return None
        with model_call():
            scores = model.predict([(query, text) for text in texts], batch_size=64)
        return [min(max(float(s), 0.0), 1.0) for s in scores]

    def _load(self):
        """The model, or None if it can't be loaded now (no network, a wrong name): a
        search must still answer, ranked by the formula (BE-009)."""
        with self._loading:
            if self._model is None and time.monotonic() >= self._failed_until:
                try:
                    import torch
                    from sentence_transformers import CrossEncoder

                    pin_threads()
                    # A sigmoid always, whatever the model's own config says, so every
                    # model's scores share the 0..1 range the other signals use.
                    self._model = cached_first(
                        lambda local: CrossEncoder(
                            self._model_name,
                            device="cpu",
                            activation_fn=torch.nn.Sigmoid(),
                            revision=self._revision,
                            local_files_only=local,
                        ),
                        self._model_name,
                    )
                except Exception as exc:  # any failure to fetch or build the model
                    self._failed_until = time.monotonic() + RETRY_LOAD_SECONDS
                    log.error(
                        "rerank model %s can't be loaded (%s); ranking without it, "
                        "trying again in %.0f s",
                        self._model_name,
                        exc,
                        RETRY_LOAD_SECONDS,
                    )
        return self._model


def reranker_from_settings(settings: Settings) -> Reranker | None:
    if not settings.rerank_model:
        return None
    return CrossEncoderReranker(settings.rerank_model, settings.rerank_revision)

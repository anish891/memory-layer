import threading
from typing import Protocol

import numpy as np

from memory_layer.coalesce import Coalescer
from memory_layer.model_cpu import cached_first, model_call, pin_threads, revision_for

EMBEDDING_DIM = 384  # must match vector(384) in the memories table

# Searches embed one query each. A small model's forward pass is mostly Python
# overhead that holds the GIL, so concurrent single-query calls don't run in parallel;
# queued together they cost about one call. Measured with 30 concurrent searches.
COALESCE_UP_TO = 4  # texts per call that may wait to share a batch
COALESCE_MAX_TEXTS = 64  # texts embedded in one shared batch at most


class Embedder(Protocol):
    def embed(self, texts: list[str]) -> np.ndarray:
        """Return one unit-length row per text, shape (len(texts), EMBEDDING_DIM)."""
        ...


class SentenceTransformerEmbedder:
    """Local embeddings. The model downloads once (~130 MB) and loads on first use,
    so importing this module or starting the API stays fast."""

    def __init__(self, model_name: str, revision: str | None = None) -> None:
        self._model_name = model_name
        self._revision = revision_for(model_name, revision)
        self._model = None
        self._loading = threading.Lock()  # requests arrive on several threads
        self._queries: Coalescer[list[str], np.ndarray] = Coalescer(
            max_size=COALESCE_MAX_TEXTS, size=len
        )

    def embed(self, texts: list[str]) -> np.ndarray:
        if not texts:
            return np.empty((0, EMBEDDING_DIM), dtype=np.float32)
        if len(texts) <= COALESCE_UP_TO:
            # A search's query or two: embedded together with other searches' that
            # arrive while the model is busy (one forward pass, not one each).
            return self._queries.run(texts, self._encode_each)
        return self._encode(texts)

    def _encode_each(self, calls: list[list[str]]) -> list[np.ndarray]:
        """Several callers' texts in one forward pass, split back per caller."""
        vectors = self._encode([text for texts in calls for text in texts])
        rows, start = [], 0
        for texts in calls:
            rows.append(vectors[start : start + len(texts)])
            start += len(texts)
        return rows

    def _encode(self, texts: list[str]) -> np.ndarray:
        model = self._load()
        with model_call():
            vectors = model.encode(texts, normalize_embeddings=True)
        return np.asarray(vectors, dtype=np.float32)

    def _load(self):
        with self._loading:
            if self._model is None:
                from sentence_transformers import SentenceTransformer

                pin_threads()
                model = cached_first(
                    lambda local: SentenceTransformer(
                        self._model_name,
                        device="cpu",
                        revision=self._revision,
                        local_files_only=local,
                    ),
                    self._model_name,
                )
                dim = model.get_embedding_dimension()
                if dim != EMBEDDING_DIM:
                    raise ValueError(
                        f"{self._model_name} makes {dim}-dim vectors, schema expects 384"
                    )
                self._model = model
        return self._model

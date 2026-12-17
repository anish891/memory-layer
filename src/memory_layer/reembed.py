"""Re-embed every stored memory, turn and document chunk with the configured model.

    uv run python -m memory_layer.reembed --check   # what's recorded vs configured; no change
    uv run python -m memory_layer.reembed           # rewrite every vector, then record the model

Run it after changing MEMORY_LAYER_EMBEDDING_MODEL: until then /health/ready answers 503
("embedding model changed"), because vectors from two models can't be compared. Stop
the API first, or accept that search mixes old and new vectors while it runs. Vectors
are stored as vector(384): a model with another dimension needs a migration too.
"""

import argparse
import sys

from memory_layer.config import Settings, get_settings
from memory_layer.embeddings import Embedder, SentenceTransformerEmbedder
from memory_layer.storage import Session, script_session

KINDS = ("memory", "turn", "chunk")
BATCH = 256


def reembed(session: Session, embedder: Embedder, model: str, *, batch: int = BATCH) -> dict:
    """Rewrite every kind's vectors from their stored text, then record the model.
    Returns how many of each were rewritten."""
    counts = {}
    for kind in KINDS:
        done, after = 0, None
        while True:
            page = session.vectors.page(kind, after=after, limit=batch)
            if not page:
                break
            vectors = embedder.embed([text for _, text in page])
            with session.transaction():
                session.vectors.set_embeddings(
                    kind,
                    [(row_id, vector) for (row_id, _), vector in zip(page, vectors, strict=True)],
                )
            done += len(page)
            after = page[-1][0]
        counts[kind] = done
    with session.transaction():
        session.vectors.set_model(model)
    return counts


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--check", action="store_true", help="report only; change nothing")
    args = parser.parse_args(argv)
    settings = get_settings()
    with script_session(settings) as session:
        recorded = session.vectors.model()
        print(f"recorded model:   {recorded or '(none yet)'}")
        print(f"configured model: {settings.embedding_model}")
        for kind in KINDS:
            print(f"  {kind}s with a vector: {session.vectors.count(kind)}")
        if args.check:
            return 0 if recorded in (None, settings.embedding_model) else 1
        counts = reembed(session, _embedder(settings), settings.embedding_model)
    print("re-embedded " + ", ".join(f"{n} {kind}s" for kind, n in counts.items()))
    return 0


def _embedder(settings: Settings) -> Embedder:
    return SentenceTransformerEmbedder(settings.embedding_model, settings.embedding_revision)


if __name__ == "__main__":
    sys.exit(main())

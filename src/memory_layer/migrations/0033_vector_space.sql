-- Which embedding model made the stored vectors (memories, turns, chunks). One row,
-- filled in by the first readiness check (the configured model) and by
-- python -m memory_layer.reembed. A different MEMORY_LAYER_EMBEDDING_MODEL from the one
-- recorded makes /health/ready answer 503: vectors from two models can't be compared.
CREATE TABLE vector_space (
    one             boolean PRIMARY KEY DEFAULT true CHECK (one),
    embedding_model text NOT NULL,
    set_at          timestamptz NOT NULL DEFAULT now()
);

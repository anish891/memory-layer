CREATE EXTENSION IF NOT EXISTS vector;

-- One row per version of a fact. Old versions are never deleted: a refinement or
-- contradiction closes the old row (status / valid_to) and inserts a new one.
CREATE TABLE memories (
    id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id             text,
    agent_id            text,
    session_id          text,
    text                text NOT NULL,
    entities            text[] NOT NULL DEFAULT '{}',
    -- bge-small-en-v1.5 produces 384-dim vectors. Nullable so forget can purge it.
    embedding           vector(384),
    confidence          real NOT NULL CHECK (confidence BETWEEN 0 AND 1),
    status              text NOT NULL DEFAULT 'active'
                        CHECK (status IN ('active', 'superseded', 'conflicted', 'forgotten')),
    valid_from          timestamptz NOT NULL DEFAULT now(),
    valid_to            timestamptz,
    last_accessed_at    timestamptz,
    access_count        integer NOT NULL DEFAULT 0,
    created_at          timestamptz NOT NULL DEFAULT now(),
    version             integer NOT NULL DEFAULT 1 CHECK (version >= 1),
    -- Links a new version to the row it replaced, so history can walk the chain.
    previous_version_id uuid REFERENCES memories (id),

    CONSTRAINT memories_has_scope CHECK (
        user_id IS NOT NULL OR agent_id IS NOT NULL OR session_id IS NOT NULL
    ),
    CONSTRAINT memories_valid_window CHECK (valid_to IS NULL OR valid_to >= valid_from)
);

CREATE INDEX memories_user_status_idx ON memories (user_id, status);
CREATE INDEX memories_agent_status_idx ON memories (agent_id, status);
CREATE INDEX memories_embedding_idx ON memories USING hnsw (embedding vector_cosine_ops);

CREATE TABLE provenance (
    id                bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    memory_id         uuid NOT NULL REFERENCES memories (id),
    source_message_id text NOT NULL,
    -- Nullable so forget can purge the raw text while keeping the record that it existed.
    source_excerpt    text,
    extractor_model   text NOT NULL,
    prompt_version    text NOT NULL,
    created_at        timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX provenance_memory_idx ON provenance (memory_id);

-- Append-only, hash-chained. seq is assigned by the application under a lock (not an
-- identity column) so a rolled-back insert can't leave a gap that looks like tampering.
-- memory_id has no foreign key on purpose: the log must outlive whatever it describes.
CREATE TABLE audit_log (
    seq          bigint PRIMARY KEY CHECK (seq >= 1),
    memory_id    uuid,
    action       text NOT NULL
                 CHECK (action IN ('ADD', 'UPDATE', 'SUPERSEDE', 'CONFLICT', 'ACCESS', 'FORGET')),
    actor        text NOT NULL,
    reason       text,
    payload_json jsonb NOT NULL DEFAULT '{}',
    created_at   timestamptz NOT NULL,
    prev_hash    char(64) NOT NULL,
    hash         char(64) NOT NULL UNIQUE
);

CREATE INDEX audit_log_memory_idx ON audit_log (memory_id);

CREATE FUNCTION audit_log_reject_change() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'audit_log is append-only (% rejected)', TG_OP;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER audit_log_append_only
    BEFORE UPDATE OR DELETE ON audit_log
    FOR EACH ROW EXECUTE FUNCTION audit_log_reject_change();

CREATE TRIGGER audit_log_no_truncate
    BEFORE TRUNCATE ON audit_log
    FOR EACH STATEMENT EXECUTE FUNCTION audit_log_reject_change();

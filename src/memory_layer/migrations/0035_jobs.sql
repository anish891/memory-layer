-- Background jobs: document ingests and imports sent with ?wait=false, and hook saves.
-- The request (and an uploaded file's bytes) are kept only until the job ends, and
-- forget clears them for the user's jobs; a queued job of a forgotten user is
-- cancelled. started_seq is the audit head when the job was queued: a forget logged
-- after it stops what the job would write (memory/owners.py).
CREATE TABLE jobs (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    kind         text NOT NULL CHECK (kind IN ('document', 'import', 'add')),
    user_id      text,
    actor        text NOT NULL,
    request      jsonb NOT NULL,
    data         bytea,
    status       text NOT NULL DEFAULT 'queued'
                 CHECK (status IN ('queued', 'running', 'done', 'failed', 'cancelled')),
    attempts     integer NOT NULL DEFAULT 0,
    result       jsonb,
    error        text,
    started_seq  bigint NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    started_at   timestamptz,
    finished_at  timestamptz
);
CREATE INDEX jobs_waiting_idx ON jobs (created_at) WHERE status IN ('queued', 'running');
CREATE INDEX jobs_user_idx ON jobs (user_id, created_at DESC);

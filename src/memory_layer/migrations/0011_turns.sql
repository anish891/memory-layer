-- The conversation turns that memories are extracted from, kept and searchable.
-- Extraction keeps facts and drops episodes (how someone felt, what they made), which
-- later questions often ask about; the turns keep them. They're also the strongest
-- receipt for a memory: the exact words it came from.
CREATE TABLE turns (
    id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id        text,
    agent_id       text,
    session_id     text,
    message_id     text NOT NULL,       -- the id memories' provenance points to
    role           text NOT NULL,
    content        text,                -- NULL once forgotten
    said_at        text,                -- the message's timestamp, as given
    asr_confidence real,
    embedding      vector(384),         -- NULL once forgotten
    created_at     timestamptz NOT NULL DEFAULT now(),
    forgotten_at   timestamptz,

    CONSTRAINT turns_has_scope CHECK (
        user_id IS NOT NULL OR agent_id IS NOT NULL OR session_id IS NOT NULL
    ),
    CONSTRAINT turns_forgotten_means_purged CHECK (
        (forgotten_at IS NULL) = (content IS NOT NULL)
        AND (forgotten_at IS NULL OR embedding IS NULL)
    )
);

CREATE INDEX turns_user_idx ON turns (user_id) WHERE forgotten_at IS NULL;
CREATE INDEX turns_agent_idx ON turns (agent_id) WHERE forgotten_at IS NULL;

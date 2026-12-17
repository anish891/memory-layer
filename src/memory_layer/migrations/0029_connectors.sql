-- Connectors run outside the API (an app, a script, memory-layer-gmail/-web/-gdrive) and
-- push documents with an API key. The server keeps only what it needs to attribute
-- documents and to undo everything a connector taught: no credentials, no config, no
-- sync cursor. Those stay with the connector.
CREATE TABLE connectors (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    type            text NOT NULL CHECK (type ~ '^[a-z][a-z0-9_-]{0,39}$'),
    -- A label for people ("Support Drive"). Like a forget reason, it is kept: don't
    -- put personal details in it.
    name            text NOT NULL CHECK (length(name) BETWEEN 1 AND 200),
    user_id         text,
    agent_id        text,
    session_id      text,
    status          text NOT NULL DEFAULT 'active'
                    CHECK (status IN ('active', 'paused', 'disconnected')),
    created_by      text NOT NULL,      -- the key that created it
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now(),
    disconnected_at timestamptz,
    last_sync_at    timestamptz,
    last_sync       jsonb,               -- the last run's counts, as the connector reported

    CONSTRAINT connectors_has_scope CHECK (
        user_id IS NOT NULL OR agent_id IS NOT NULL OR session_id IS NOT NULL
    ),
    CONSTRAINT connectors_disconnected_at_matches_status
        CHECK ((status = 'disconnected') = (disconnected_at IS NOT NULL))
);
CREATE INDEX connectors_user_idx ON connectors (user_id, status);

ALTER TABLE documents
    ADD CONSTRAINT documents_connector_fk FOREIGN KEY (connector_id) REFERENCES connectors (id);

-- Generic kinds and metadata, so an application can bring its own vocabulary
-- ("profile", "preference", "issue", "episodic") and its own fields ("due_at",
-- "status") without schema changes here.
ALTER TABLE memories DROP CONSTRAINT memories_kind_check;
ALTER TABLE memories ADD CONSTRAINT memories_kind_check
    CHECK (length(kind) BETWEEN 1 AND 40);

-- item_state (open/closed) stays available for kinds with a lifecycle, but no longer
-- has to follow from the kind: an app may track lifecycle in metadata instead.
ALTER TABLE memories DROP CONSTRAINT memories_items_have_a_state;

ALTER TABLE memories
    ADD COLUMN metadata   jsonb NOT NULL DEFAULT '{}',
    ADD COLUMN expires_at timestamptz;

CREATE INDEX memories_user_kind_status_idx ON memories (user_id, kind, status);
CREATE INDEX memories_metadata_idx ON memories USING gin (metadata);

-- Metadata can hold personal details, so a forgotten memory must not keep any.
ALTER TABLE memories DROP CONSTRAINT memories_forgotten_means_purged;
ALTER TABLE memories ADD CONSTRAINT memories_forgotten_means_purged
    CHECK (status <> 'forgotten' OR (
        text IS NULL AND embedding IS NULL AND entities = '{}'
        AND owed_by IS NULL AND closed_note IS NULL AND original_text IS NULL
        AND metadata = '{}'
    ));

-- Per-source details the application wants kept with provenance (for example the
-- original wording, its language, speech-to-text confidence). Purged on forget.
ALTER TABLE provenance ADD COLUMN extra jsonb NOT NULL DEFAULT '{}';

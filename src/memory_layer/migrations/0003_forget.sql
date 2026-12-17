-- A forgotten memory stays as a tombstone (its id, scope, timestamps and version links)
-- so history and the audit log still make sense, but everything that says what the
-- user said is gone. The constraints make the database refuse a half-done forget.
ALTER TABLE memories
    ALTER COLUMN text DROP NOT NULL,
    ADD COLUMN forgotten_at timestamptz,
    ADD CONSTRAINT memories_forgotten_at_matches_status
        CHECK ((status = 'forgotten') = (forgotten_at IS NOT NULL)),
    ADD CONSTRAINT memories_forgotten_means_purged
        CHECK (status <> 'forgotten' OR (text IS NULL AND embedding IS NULL AND entities = '{}')),
    ADD CONSTRAINT memories_text_present_unless_forgotten
        CHECK (status = 'forgotten' OR text IS NOT NULL);

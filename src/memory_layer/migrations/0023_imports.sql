-- Imports: documents and threads brought in from other systems (Gmail, Notion, a
-- file), one row per version imported. The ids are the caller's own and must not
-- hold personal data (the connector makes them opaque): message ids reach provenance
-- and audit payloads. Nothing of the content is kept here; forget deletes the rows.
CREATE TABLE imports (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id      text NOT NULL,
    source_id    text NOT NULL,   -- e.g. gmail:<account hash>:<thread id>
    kind         text NOT NULL,   -- gmail, notion, drive, file, ...
    version      text NOT NULL,   -- the source's own version, e.g. a thread's historyId
    message_ids  text[] NOT NULL, -- as written to provenance and turns
    facts_extracted integer NOT NULL DEFAULT 0,
    imported_at  timestamptz NOT NULL DEFAULT now(),
    reverted_at  timestamptz
);
-- A version is imported once; after a revert it may be imported again.
CREATE UNIQUE INDEX imports_version_idx ON imports (user_id, source_id, version)
    WHERE reverted_at IS NULL;
CREATE INDEX imports_user_idx ON imports (user_id, kind, imported_at DESC);

-- IMPORT: a source version was imported. The entry holds ids and counts only.
ALTER TABLE audit_log DROP CONSTRAINT audit_log_action_check;
ALTER TABLE audit_log ADD CONSTRAINT audit_log_action_check CHECK (
    action IN ('ADD', 'UPDATE', 'SUPERSEDE', 'CONFLICT', 'ACCESS', 'FORGET',
               'CONFIRM', 'REJECT', 'EXPIRE', 'KEY_CREATE', 'KEY_REVOKE',
               'QUARANTINE', 'REVERT', 'RESTORE', 'PROFILE', 'REFLECT', 'SCREEN',
               'IMPORT')
    OR action ~ '^APP_[A-Z][A-Z0-9_]{0,35}$'
);

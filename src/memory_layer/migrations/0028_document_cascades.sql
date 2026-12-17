-- A memory whose only source was an earlier version of a document that has since
-- changed: still believed, but flagged until someone confirms or rejects it (or a
-- later version states it again).
ALTER TABLE memories ADD COLUMN source_changed_at timestamptz;
CREATE INDEX memories_source_changed_idx ON memories (user_id)
    WHERE source_changed_at IS NOT NULL;

-- When a version's facts were compared with the version before it: once its chunks
-- have all been read for facts (or at once, when facts aren't extracted).
ALTER TABLE document_versions ADD COLUMN sources_checked_at timestamptz;

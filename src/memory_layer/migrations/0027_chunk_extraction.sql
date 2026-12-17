-- When facts were last extracted from a chunk. Sending a document again extracts only
-- the chunks not done yet, so a capped or interrupted extraction finishes on retry.
ALTER TABLE chunks ADD COLUMN facts_extracted_at timestamptz;
CREATE INDEX chunks_to_extract_idx ON chunks (document_version_id)
    WHERE facts_extracted_at IS NULL AND status = 'active';

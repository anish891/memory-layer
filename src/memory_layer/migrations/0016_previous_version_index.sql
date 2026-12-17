-- Following a version forward (explain, history, conflicts, revert) filters on
-- previous_version_id; without an index each lookup scanned every user's memories.
CREATE INDEX memories_previous_version_idx ON memories (previous_version_id)
    WHERE previous_version_id IS NOT NULL;

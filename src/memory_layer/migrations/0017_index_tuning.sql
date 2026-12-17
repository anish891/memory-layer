-- Measured with evaluation/db_latency.py (see the README's performance notes).

-- No query uses the HNSW index any more: every vector ranking picks one scope's rows
-- first and ranks them exactly (store.nearest, hybrid_candidates, nearest_turns), on
-- purpose, since a filtered approximate scan could miss a user's own memories. The
-- index still had to be maintained on every insert.
DROP INDEX IF EXISTS memories_embedding_idx;

-- Searches touch their hits (last_accessed_at, access_count). Spare room in each page
-- lets those updates stay HOT (no new index entries) on pages written from now on.
ALTER TABLE memories SET (fillfactor = 85);

-- Scopes that name only a session had no index to start from.
CREATE INDEX memories_session_status_idx ON memories (session_id, status)
    WHERE session_id IS NOT NULL;
CREATE INDEX turns_session_idx ON turns (session_id)
    WHERE forgotten_at IS NULL AND session_id IS NOT NULL;

-- The expiry job looks for memories past expires_at, which few memories have.
CREATE INDEX memories_expires_idx ON memories (expires_at)
    WHERE expires_at IS NOT NULL AND status <> 'forgotten';

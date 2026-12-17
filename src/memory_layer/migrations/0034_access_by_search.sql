-- memory_layer: no-transaction
-- A search now writes one ACCESS entry per user it returned memories for, listing them
-- in payload_json -> 'memories' ([{memory_id, rank, score parts}]), instead of one
-- entry per memory. This finds the entries that list a given memory (explain's last
-- ranking, a memory's history). Built concurrently: the audit log is the largest table.
CREATE INDEX CONCURRENTLY IF NOT EXISTS audit_log_access_memories_idx
    ON audit_log USING gin ((payload_json -> 'memories') jsonb_path_ops)
    WHERE action = 'ACCESS'

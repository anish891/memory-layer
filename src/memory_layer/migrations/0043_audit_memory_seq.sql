-- memory_layer: no-transaction
-- "This memory's latest ranking" and its history read audit entries by memory, newest
-- first. On (memory_id) alone that read every entry of a popular memory and sorted
-- them; with seq in the index it reads from the newest end (audit DB-005).
CREATE INDEX CONCURRENTLY IF NOT EXISTS audit_log_memory_seq_idx
    ON audit_log (memory_id, seq DESC) WHERE memory_id IS NOT NULL;

-- memory_layer: no-transaction
-- An agent key reaches the user ids that start with its prefix. Filtered with
-- starts_with alone, no index served it: listing or searching without a user read every
-- memory (DB-005, PERF-007). text_pattern_ops lets a left-anchored LIKE use this index.
CREATE INDEX CONCURRENTLY IF NOT EXISTS memories_user_prefix_idx
    ON memories (user_id text_pattern_ops);

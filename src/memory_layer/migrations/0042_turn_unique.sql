-- memory_layer: no-transaction
CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS turns_one_per_message_idx ON turns (
    coalesce(user_id, ''), coalesce(agent_id, ''), coalesce(session_id, ''),
    message_id, md5(content)
) WHERE forgotten_at IS NULL;

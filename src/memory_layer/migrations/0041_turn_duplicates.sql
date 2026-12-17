-- Two adds of the same conversation at once (a client retrying after a timeout while
-- the first is still extracting) could each store a turn: the "not stored yet" check
-- had no unique index behind it (audit BE-010). Remove such duplicates, keeping the
-- first stored, so 0042 can build that index.
DELETE FROM turns t
USING turns k
WHERE t.forgotten_at IS NULL AND k.forgotten_at IS NULL
  AND coalesce(t.user_id, '') = coalesce(k.user_id, '')
  AND coalesce(t.agent_id, '') = coalesce(k.agent_id, '')
  AND coalesce(t.session_id, '') = coalesce(k.session_id, '')
  AND t.message_id = k.message_id
  AND t.content = k.content
  AND k.seq < t.seq;

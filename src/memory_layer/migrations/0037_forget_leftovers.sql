-- What forget still left (audit DB-002): when each forgotten message was sent, and a
-- forgotten user's connector names (often naming the person or their mailbox) and
-- last sync reports. Rows forgotten before this are cleaned up too, and constraints
-- now refuse a forgotten row that keeps any of it.

-- Turns: forget (and turn expiry) now clear said_at as well as the role. Older
-- tombstones kept said_at, and those from before the role was cleared kept it too.
UPDATE turns SET said_at = NULL, role = 'forgotten'
WHERE forgotten_at IS NOT NULL AND (said_at IS NOT NULL OR role <> 'forgotten');
ALTER TABLE turns DROP CONSTRAINT turns_forgotten_means_purged;
ALTER TABLE turns ADD CONSTRAINT turns_forgotten_means_purged CHECK (
    (forgotten_at IS NULL) = (content IS NOT NULL)
    AND (forgotten_at IS NULL OR (
        embedding IS NULL AND sensitivity = '{}' AND said_at IS NULL AND role = 'forgotten'
    ))
);

-- Connectors: a forgotten user's are disconnected, renamed "forgotten" and lose their
-- last sync report. A connector a forget disconnected before this is recognised by the
-- forget's audit entry, written in the same transaction as the disconnect.
ALTER TABLE connectors ADD COLUMN forgotten_at timestamptz;
UPDATE connectors c
SET name = 'forgotten', last_sync = NULL, forgotten_at = c.disconnected_at
WHERE c.status = 'disconnected'
  AND EXISTS (
      SELECT 1 FROM audit_log a
      WHERE a.action = 'FORGET' AND a.user_id = c.user_id
        AND a.created_at BETWEEN c.disconnected_at - interval '5 seconds'
                             AND c.disconnected_at + interval '5 seconds'
  );
ALTER TABLE connectors ADD CONSTRAINT connectors_forgotten_means_purged CHECK (
    forgotten_at IS NULL
    OR (status = 'disconnected' AND name = 'forgotten' AND last_sync IS NULL)
);

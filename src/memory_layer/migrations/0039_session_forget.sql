-- SESSION_FORGET: what a session stored with no user id (an anonymous chat, a call
-- before the caller was identified) forgotten together (audit LEGAL-003). No user's
-- forget reaches those rows. Its own action, so the restore replay re-applies it as
-- that, and never as a whole-user FORGET (whose replay needs a user id).
ALTER TABLE audit_log DROP CONSTRAINT audit_log_action_check;
ALTER TABLE audit_log ADD CONSTRAINT audit_log_action_check CHECK (
    action IN ('ADD', 'UPDATE', 'SUPERSEDE', 'CONFLICT', 'ACCESS', 'FORGET',
               'CONFIRM', 'REJECT', 'EXPIRE', 'KEY_CREATE', 'KEY_REVOKE',
               'QUARANTINE', 'REVERT', 'RESTORE', 'PROFILE', 'REFLECT', 'SCREEN',
               'IMPORT', 'DOC_ADD', 'DOC_VERSION', 'DOC_DELETE', 'DOC_REVERT',
               'CONNECTOR_CREATE', 'CONNECTOR_UPDATE', 'CONNECTOR_DISCONNECT', 'SYNC_RUN',
               'EXPORT', 'MEMORY_FORGET', 'SESSION_FORGET')
    OR action ~ '^APP_[A-Z][A-Z0-9_]{0,35}$'
);

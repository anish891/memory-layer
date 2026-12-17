-- EXPORT: an admin exported everything stored about a user (an access or portability
-- request). The entry names the user and who asked; the export itself isn't kept.
ALTER TABLE audit_log DROP CONSTRAINT audit_log_action_check;
ALTER TABLE audit_log ADD CONSTRAINT audit_log_action_check CHECK (
    action IN ('ADD', 'UPDATE', 'SUPERSEDE', 'CONFLICT', 'ACCESS', 'FORGET',
               'CONFIRM', 'REJECT', 'EXPIRE', 'KEY_CREATE', 'KEY_REVOKE',
               'QUARANTINE', 'REVERT', 'RESTORE', 'PROFILE', 'REFLECT', 'SCREEN',
               'IMPORT', 'DOC_ADD', 'DOC_VERSION', 'DOC_DELETE', 'DOC_REVERT',
               'CONNECTOR_CREATE', 'CONNECTOR_UPDATE', 'CONNECTOR_DISCONNECT', 'SYNC_RUN',
               'EXPORT')
    OR action ~ '^APP_[A-Z][A-Z0-9_]{0,35}$'
);

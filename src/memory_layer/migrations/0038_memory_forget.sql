-- MEMORY_FORGET: one memory forgotten (with its versions, the observations drawn from
-- it, and the messages it was learned from), not a whole user (audit LEGAL-003). Its
-- own action, so the restore replay (memory/reforget.py) re-applies it as that, never
-- as a whole-user FORGET.
ALTER TABLE audit_log DROP CONSTRAINT audit_log_action_check;
ALTER TABLE audit_log ADD CONSTRAINT audit_log_action_check CHECK (
    action IN ('ADD', 'UPDATE', 'SUPERSEDE', 'CONFLICT', 'ACCESS', 'FORGET',
               'CONFIRM', 'REJECT', 'EXPIRE', 'KEY_CREATE', 'KEY_REVOKE',
               'QUARANTINE', 'REVERT', 'RESTORE', 'PROFILE', 'REFLECT', 'SCREEN',
               'IMPORT', 'DOC_ADD', 'DOC_VERSION', 'DOC_DELETE', 'DOC_REVERT',
               'CONNECTOR_CREATE', 'CONNECTOR_UPDATE', 'CONNECTOR_DISCONNECT', 'SYNC_RUN',
               'EXPORT', 'MEMORY_FORGET')
    OR action ~ '^APP_[A-Z][A-Z0-9_]{0,35}$'
);

-- Audit actions for confirming, rejecting and expiring memories, plus application
-- events. Applications name theirs with an APP_ prefix (APP_REDACTED, APP_CONSENT),
-- so they can never be mistaken for memory_layer's own actions.
ALTER TABLE audit_log DROP CONSTRAINT audit_log_action_check;
ALTER TABLE audit_log ADD CONSTRAINT audit_log_action_check CHECK (
    action IN ('ADD', 'UPDATE', 'SUPERSEDE', 'CONFLICT', 'ACCESS', 'FORGET',
               'CONFIRM', 'REJECT', 'EXPIRE')
    OR action ~ '^APP_[A-Z][A-Z0-9_]{0,35}$'
);

-- Whose entry this is, so "everything about this user" doesn't need a payload scan.
-- It is part of the hashed data when set; older entries without it verify unchanged.
ALTER TABLE audit_log ADD COLUMN user_id text;
CREATE INDEX audit_log_user_idx ON audit_log (user_id, seq) WHERE user_id IS NOT NULL;

-- A provenance row for the message in which a person confirmed a memory.
ALTER TABLE provenance DROP CONSTRAINT provenance_relation_check;
ALTER TABLE provenance ADD CONSTRAINT provenance_relation_check
    CHECK (relation IN ('NEW', 'DUPLICATE', 'REFINES', 'CONTRADICTS', 'CONFIRMS'));

-- Sensitive-data screening (memory/sensitive.py).
--
-- sensitivity: the categories screening found in a memory ('payment_card', 'aadhaar',
-- 'pan', 'health'), so searches can include or exclude them. Values themselves are
-- redacted or blocked before they get here; a tag only says what kind of thing it is.
-- Forgetting clears it: even the fact that someone had health details is personal.
ALTER TABLE memories ADD COLUMN sensitivity text[] NOT NULL DEFAULT '{}';
CREATE INDEX memories_sensitivity_idx ON memories USING gin (sensitivity)
    WHERE sensitivity <> '{}';

ALTER TABLE memories DROP CONSTRAINT memories_forgotten_means_purged;
ALTER TABLE memories ADD CONSTRAINT memories_forgotten_means_purged
    CHECK (status <> 'forgotten' OR (
        text IS NULL AND embedding IS NULL AND entities = '{}'
        AND owed_by IS NULL AND closed_note IS NULL AND original_text IS NULL
        AND metadata = '{}' AND sensitivity = '{}'
    ));

-- SCREEN: an add had sensitive values redacted, or facts refused, before anything was
-- stored. The entry holds counts by category, never the values.
ALTER TABLE audit_log DROP CONSTRAINT audit_log_action_check;
ALTER TABLE audit_log ADD CONSTRAINT audit_log_action_check CHECK (
    action IN ('ADD', 'UPDATE', 'SUPERSEDE', 'CONFLICT', 'ACCESS', 'FORGET',
               'CONFIRM', 'REJECT', 'EXPIRE', 'KEY_CREATE', 'KEY_REVOKE',
               'QUARANTINE', 'REVERT', 'RESTORE', 'PROFILE', 'REFLECT', 'SCREEN')
    OR action ~ '^APP_[A-Z][A-Z0-9_]{0,35}$'
);

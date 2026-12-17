-- Defending memory against poisoning (OWASP Agentic Top 10, ASI06).
--
-- trust: where a memory's first source came from. 'user' is what the person said,
-- 'agent' what the assistant said, 'external' tool output or a document the agent
-- read (the usual route for indirect prompt injection), 'app' facts an application
-- extracted itself, 'derived' observations memory_layer inferred from other memories.
ALTER TABLE memories ADD COLUMN trust text NOT NULL DEFAULT 'user'
    CHECK (trust IN ('user', 'agent', 'external', 'app', 'derived'));
ALTER TABLE provenance ADD COLUMN trust text
    CHECK (trust IS NULL OR trust IN ('user', 'agent', 'external', 'app', 'derived'));

-- 'quarantined': the write policy found something that reads like an instruction to
-- the agent. Never searched by default, never reconciled with, until a person
-- releases or rejects it. 'reverted': undone by a bulk revert of its sources.
ALTER TABLE memories DROP CONSTRAINT memories_status_check;
ALTER TABLE memories ADD CONSTRAINT memories_status_check CHECK (status IN (
    'active', 'superseded', 'conflicted', 'forgotten', 'unconfirmed', 'rejected',
    'quarantined', 'reverted'
));

-- A reverted source: its turn stops being returned, and its provenance row stays as
-- the record that it once contributed.
ALTER TABLE provenance ADD COLUMN reverted_at timestamptz;
ALTER TABLE turns ADD COLUMN source text NOT NULL DEFAULT 'user'
    CHECK (source IN ('user', 'agent', 'external', 'app'));
ALTER TABLE turns ADD COLUMN reverted_at timestamptz;

CREATE INDEX provenance_source_idx ON provenance (source_message_id);

ALTER TABLE audit_log DROP CONSTRAINT audit_log_action_check;
ALTER TABLE audit_log ADD CONSTRAINT audit_log_action_check CHECK (
    action IN ('ADD', 'UPDATE', 'SUPERSEDE', 'CONFLICT', 'ACCESS', 'FORGET',
               'CONFIRM', 'REJECT', 'EXPIRE', 'KEY_CREATE', 'KEY_REVOKE',
               'QUARANTINE', 'REVERT', 'RESTORE', 'PROFILE', 'REFLECT')
    OR action ~ '^APP_[A-Z][A-Z0-9_]{0,35}$'
);

-- Observations memory_layer derived from other memories cite them as their sources.
ALTER TABLE provenance DROP CONSTRAINT provenance_relation_check;
ALTER TABLE provenance ADD CONSTRAINT provenance_relation_check CHECK (
    relation IN ('NEW', 'DUPLICATE', 'REFINES', 'CONTRADICTS', 'CONFIRMS', 'DERIVED')
);

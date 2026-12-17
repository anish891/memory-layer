-- API keys. Only a SHA-256 of the secret is stored: keys are long random strings, so
-- a fast hash is enough, and a database dump doesn't give anyone a working key.
-- admin keys can do everything; agent keys only touch user ids starting with
-- user_prefix (e.g. 'supportbot:').
CREATE TABLE api_keys (
    id           text PRIMARY KEY,                -- public part of the key
    name         text NOT NULL UNIQUE,            -- recorded as the actor in the audit log
    secret_hash  char(64) NOT NULL,
    role         text NOT NULL CHECK (role IN ('admin', 'agent')),
    user_prefix  text,
    created_at   timestamptz NOT NULL DEFAULT now(),
    last_used_at timestamptz,
    revoked_at   timestamptz,

    CONSTRAINT api_keys_agents_have_a_prefix
        CHECK ((role = 'agent') = (user_prefix IS NOT NULL AND length(user_prefix) > 0))
);

-- Creating and revoking keys is recorded in the hash-chained log too.
ALTER TABLE audit_log DROP CONSTRAINT audit_log_action_check;
ALTER TABLE audit_log ADD CONSTRAINT audit_log_action_check CHECK (
    action IN ('ADD', 'UPDATE', 'SUPERSEDE', 'CONFLICT', 'ACCESS', 'FORGET',
               'CONFIRM', 'REJECT', 'EXPIRE', 'KEY_CREATE', 'KEY_REVOKE')
    OR action ~ '^APP_[A-Z][A-Z0-9_]{0,35}$'
);

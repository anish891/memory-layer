-- Retried and concurrent ingests no longer repeat paid LLM work.
--
-- A chunk is claimed before its facts are extracted, so two ingests of one document
-- (a client retrying after a proxy timeout, a connector re-run) read each chunk once.
-- A claim older than a request could last is ignored: its process is gone.
ALTER TABLE chunks ADD COLUMN extraction_claimed_at timestamptz;

-- POST /memories/add with an Idempotency-Key header: the first request's answer,
-- kept for 24 hours and given to a retry with the same key and body instead of
-- extracting again. Erased by forget (user_id) and by the expiry job (created_at).
CREATE TABLE idempotent_requests (
    caller        text NOT NULL,       -- the key's name: one key can't replay another's
    key           text NOT NULL,
    user_id       text,
    request_hash  text NOT NULL,       -- the body, so a reused key with other content is refused
    status        text NOT NULL CHECK (status IN ('running', 'done')),
    response      jsonb,
    created_at    timestamptz NOT NULL DEFAULT now(),
    finished_at   timestamptz,
    PRIMARY KEY (caller, key)
);
CREATE INDEX idempotent_requests_created_idx ON idempotent_requests (created_at);
CREATE INDEX idempotent_requests_user_idx ON idempotent_requests (user_id);

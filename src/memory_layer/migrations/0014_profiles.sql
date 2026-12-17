-- A short profile of each user, written by the LLM from their current memories. Every
-- line cites the memories it rests on, so a profile is as explainable as a search
-- result, and a line whose memories were since replaced, reverted or forgotten is
-- flagged stale when read. One row per user: refreshing replaces it (the audit log
-- keeps a PROFILE entry per version, with ids only). Forget deletes it.
CREATE TABLE profiles (
    user_id        text PRIMARY KEY,
    version        integer NOT NULL CHECK (version >= 1),
    lines          jsonb NOT NULL,      -- [{"text": ..., "memory_ids": [...]}]
    model          text NOT NULL,
    prompt_version text NOT NULL,
    memories_read  integer NOT NULL,
    created_at     timestamptz NOT NULL DEFAULT now()
);

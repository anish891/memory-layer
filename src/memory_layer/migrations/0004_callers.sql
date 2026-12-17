-- Phone callers. The number itself is never stored: only an HMAC of its E.164 form,
-- keyed with a server secret, which is enough to recognise the next call from it.
-- A caller's id is used as the user_id of their memories.
CREATE TABLE callers (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    phone_hmac   char(64) UNIQUE,  -- NULL once forgotten: the number can't be relinked
    created_at   timestamptz NOT NULL DEFAULT now(),
    last_seen_at timestamptz NOT NULL DEFAULT now(),
    forgotten_at timestamptz,

    CONSTRAINT callers_forgotten_means_unlinked
        CHECK ((forgotten_at IS NULL) = (phone_hmac IS NOT NULL))
);

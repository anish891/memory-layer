-- Closing gaps in sensitive-data screening (memory/sensitive.py).
--
-- Turns carry the labels of the message they keep, so a search that excludes health
-- details doesn't return the turn "I was diagnosed with ..." alongside the memories it
-- left out. Forgetting clears them, as for memories.
ALTER TABLE turns ADD COLUMN sensitivity text[] NOT NULL DEFAULT '{}';
ALTER TABLE turns DROP CONSTRAINT turns_forgotten_means_purged;
ALTER TABLE turns ADD CONSTRAINT turns_forgotten_means_purged CHECK (
    (forgotten_at IS NULL) = (content IS NOT NULL)
    AND (forgotten_at IS NULL OR (embedding IS NULL AND sensitivity = '{}'))
);

-- Categories a key may never read, whatever its requests ask for: memories, turns,
-- profile lines and prefetch items with any of these labels are left out, and such a
-- memory answers 404, as if it didn't exist. Set with keys create --deny-sensitivity.
ALTER TABLE api_keys ADD COLUMN deny_sensitivity text[] NOT NULL DEFAULT '{}';

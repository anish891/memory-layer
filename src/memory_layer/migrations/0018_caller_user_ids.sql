-- A caller's user id was their bare UUID, so an agent key whose prefix looked like the
-- start of one ("a", "cafe", "0") could reach callers' memories. New callers get
-- "caller:<uuid>". Existing callers keep the id their memories and hash-chained audit
-- entries already use (the chain can't be rewritten); keys.create refuses prefixes
-- that could match a bare UUID, which covers them.
ALTER TABLE callers ADD COLUMN user_id text;
UPDATE callers SET user_id = id::text;
ALTER TABLE callers ALTER COLUMN user_id SET NOT NULL;
ALTER TABLE callers ADD CONSTRAINT callers_user_id_key UNIQUE (user_id);

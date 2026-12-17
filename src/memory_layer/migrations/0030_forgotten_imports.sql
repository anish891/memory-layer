-- Messages a forgotten user's imports had brought in. Forget deletes the imports rows,
-- which are also how an import recognises messages it has seen; without this table, a
-- Gmail thread that gets one new reply after a forget would bring every old message of
-- it back. Only a hash of the user id and the stored message id is kept: enough to
-- recognise a message sent again for that user, not to say whose it was.
CREATE TABLE forgotten_import_messages (
    message_hash text PRIMARY KEY,  -- sha256 hex of user id, 0x1f, stored message id
    forgotten_at timestamptz NOT NULL DEFAULT now()
);

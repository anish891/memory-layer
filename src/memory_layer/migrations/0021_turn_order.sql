-- The order turns were kept in. Every turn of one add gets the same created_at (one
-- transaction's now()), and ids are random, so without this a conversation can't be
-- shown in the order it was said. Existing rows are numbered in storage order.
ALTER TABLE turns ADD COLUMN seq bigint GENERATED ALWAYS AS IDENTITY;
CREATE INDEX turns_user_seq_idx ON turns (user_id, seq) WHERE forgotten_at IS NULL;

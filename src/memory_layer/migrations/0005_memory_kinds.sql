-- Commitments ("we'll call you back tomorrow") and complaints ("my order arrived
-- broken") are memories with a lifecycle: open until someone closes them. Facts have
-- no lifecycle, so their item_state stays NULL.
ALTER TABLE memories
    ADD COLUMN kind        text NOT NULL DEFAULT 'fact'
                           CHECK (kind IN ('fact', 'commitment', 'complaint')),
    ADD COLUMN item_state  text CHECK (item_state IN ('open', 'closed')),
    ADD COLUMN due_date    date,
    ADD COLUMN owed_by     text,  -- who has to act on a commitment: "user", "agent", a name
    ADD COLUMN closed_at   timestamptz,
    ADD COLUMN closed_note text,
    ADD CONSTRAINT memories_items_have_a_state
        CHECK ((kind = 'fact') = (item_state IS NULL)),
    ADD CONSTRAINT memories_closed_items_say_when
        CHECK ((item_state = 'closed') = (closed_at IS NOT NULL));

-- owed_by and closed_note can name people, so a forgotten memory must not keep them.
ALTER TABLE memories DROP CONSTRAINT memories_forgotten_means_purged;
ALTER TABLE memories ADD CONSTRAINT memories_forgotten_means_purged
    CHECK (status <> 'forgotten' OR (
        text IS NULL AND embedding IS NULL AND entities = '{}'
        AND owed_by IS NULL AND closed_note IS NULL
    ));

-- What a call-start prefetch asks for: a caller's open commitments and complaints.
CREATE INDEX memories_open_items_idx ON memories (user_id, kind)
    WHERE item_state = 'open';

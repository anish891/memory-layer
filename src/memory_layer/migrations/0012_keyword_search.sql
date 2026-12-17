-- Keyword search. Vector similarity misses exact names, places, dates and ids ("what
-- did Gina buy in Lisbon?"); matching the words themselves catches them. Stemmed
-- English lexemes, so "moved" matches "moving". Generated, so they can't drift from the
-- text, and they empty themselves when forget nulls the text.
ALTER TABLE memories ADD COLUMN text_tsv tsvector
    GENERATED ALWAYS AS (to_tsvector('english', coalesce(text, ''))) STORED;

ALTER TABLE turns ADD COLUMN content_tsv tsvector
    GENERATED ALWAYS AS (to_tsvector('english', coalesce(content, ''))) STORED;

CREATE INDEX memories_text_tsv_idx ON memories USING gin (text_tsv);
CREATE INDEX turns_content_tsv_idx ON turns USING gin (content_tsv);

-- Entity names lower-cased, indexed, so "which memories name Lisbon?" is an index
-- lookup instead of a scan of every memory a user has.
CREATE FUNCTION memory_layer_lower_array(text[]) RETURNS text[]
    LANGUAGE sql IMMUTABLE PARALLEL SAFE
    RETURN ARRAY(SELECT lower(x) FROM unnest($1) AS x);

ALTER TABLE memories ADD COLUMN entities_lower text[]
    GENERATED ALWAYS AS (memory_layer_lower_array(entities)) STORED;

CREATE INDEX memories_entities_lower_idx ON memories USING gin (entities_lower);

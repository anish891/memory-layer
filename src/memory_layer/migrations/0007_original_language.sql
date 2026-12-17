-- Facts are stored in English (text) so search, comparison and the English embedding
-- model work on one language. When the caller spoke Hindi or Hinglish, the words they
-- actually used are kept alongside, untranslated, with a language tag such as
-- 'hi-Latn' (Hinglish in Latin script) or 'hi' (Devanagari).
ALTER TABLE memories
    ADD COLUMN original_text text,
    ADD COLUMN language      text CHECK (language IS NULL OR length(language) <= 20);

-- The caller's own words are personal data too.
ALTER TABLE memories DROP CONSTRAINT memories_forgotten_means_purged;
ALTER TABLE memories ADD CONSTRAINT memories_forgotten_means_purged
    CHECK (status <> 'forgotten' OR (
        text IS NULL AND embedding IS NULL AND entities = '{}'
        AND owed_by IS NULL AND closed_note IS NULL AND original_text IS NULL
    ));

-- memory_layer no longer has voice-specific features: phone-number callers, speech
-- transcript confidence, and keeping a Hindi or Hinglish speaker's original words.
-- Their data goes with them. Memories made from phone callers keep their user ids
-- ("caller:<uuid>" or a bare UUID); only the link from a phone number is dropped.
DROP TABLE callers;
ALTER TABLE provenance DROP COLUMN asr_confidence;
ALTER TABLE turns DROP COLUMN asr_confidence;

ALTER TABLE memories DROP CONSTRAINT memories_forgotten_means_purged;
ALTER TABLE memories DROP COLUMN original_text, DROP COLUMN language;
ALTER TABLE memories ADD CONSTRAINT memories_forgotten_means_purged
    CHECK (status <> 'forgotten' OR (
        text IS NULL AND embedding IS NULL AND entities = '{}'
        AND owed_by IS NULL AND closed_note IS NULL
        AND metadata = '{}' AND sensitivity = '{}'
    ));

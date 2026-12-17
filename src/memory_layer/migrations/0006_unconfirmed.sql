-- Facts heard through low-confidence speech recognition are stored as 'unconfirmed'
-- until the caller repeats them clearly or the agent confirms them. A fact the caller
-- says was misheard becomes 'rejected'. Neither status is a current belief.
ALTER TABLE memories DROP CONSTRAINT memories_status_check;
ALTER TABLE memories ADD CONSTRAINT memories_status_check CHECK (status IN (
    'active', 'superseded', 'conflicted', 'forgotten', 'unconfirmed', 'rejected'
));

-- The transcript confidence of the message a source came from, when it was speech.
ALTER TABLE provenance ADD COLUMN asr_confidence real
    CHECK (asr_confidence IS NULL OR asr_confidence BETWEEN 0 AND 1);

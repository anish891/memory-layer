-- Why the write path did what it did with each source (NEW / DUPLICATE / REFINES /
-- CONTRADICTS, plus the classifier's one-line reason). Kept here rather than in the
-- audit log because the reason can quote personal details, and provenance text is
-- purged on forget while the audit log is never edited.
ALTER TABLE provenance
    ADD COLUMN relation        text CHECK (relation IN ('NEW', 'DUPLICATE', 'REFINES', 'CONTRADICTS')),
    ADD COLUMN relation_reason text;

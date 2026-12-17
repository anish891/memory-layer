-- Records that must stand on their own, such as one summary per call. A memory with
-- reconcile = false was stored as NEW without being compared to other memories, and
-- later facts aren't compared to it either, so it is never merged into another memory
-- as a duplicate, nor replaced by one.
ALTER TABLE memories ADD COLUMN reconcile boolean NOT NULL DEFAULT true;

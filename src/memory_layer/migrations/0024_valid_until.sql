-- When a temporary fact stops being true, kept apart from valid_to. valid_to is when a
-- memory stopped being believed, which closing it (superseded, conflicted, reverted)
-- sets to now() when that comes first; the fact's own end was then lost, so a revert or
-- a settled conflict that brought it back made a trip or a short-term plan permanent.
-- Restoring a memory now sets valid_to back to valid_until (NULL: no end).
ALTER TABLE memories ADD COLUMN valid_until timestamptz;

-- Open rows still carry their own end in valid_to: active, unconfirmed or quarantined
-- ones (a past end there is the fact lapsing), and the current side of a conflict. The
-- older side of a conflict and every closed row had theirs overwritten; it can't be
-- recovered, so they keep NULL.
UPDATE memories SET valid_until = valid_to
WHERE valid_to IS NOT NULL
  AND (status IN ('active', 'unconfirmed', 'quarantined')
       OR (status = 'conflicted' AND valid_to > now()));

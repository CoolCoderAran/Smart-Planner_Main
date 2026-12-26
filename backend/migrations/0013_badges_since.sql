-- 0013_badges_since: “Reset achievements” lasts. Badges are worked out from what a student has done, so without a moment to begin at
-- all of them were back as soon as Analytics was opened. Memory reviews are only counted, not dated: the number at that moment
-- is what later ones are counted from.
ALTER TABLE users ADD COLUMN IF NOT EXISTS badges_since TIMESTAMP WITHOUT TIME ZONE;
ALTER TABLE users ADD COLUMN IF NOT EXISTS badges_reviews_before INTEGER NOT NULL DEFAULT 0;

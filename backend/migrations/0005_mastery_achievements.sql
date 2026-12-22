-- 0005_mastery_achievements: tiered Mastery badges (Consistency, Focus & Flow, Neuro-Symbolic) on
-- top of the existing achievements / user_achievements tables. Additive only: the classic badges
-- and every earned row stay as they are. Definitions are upserted by achievements.sync_catalog().

ALTER TABLE achievements ADD COLUMN IF NOT EXISTS category TEXT;       -- consistency | focus | neuro (NULL = classic)
ALTER TABLE achievements ADD COLUMN IF NOT EXISTS track TEXT;          -- badges in one track are tiers of each other
ALTER TABLE achievements ADD COLUMN IF NOT EXISTS tier SMALLINT;
ALTER TABLE achievements ADD COLUMN IF NOT EXISTS sort_order INTEGER;

-- When the student first saw the unlock (NULL = show the unlock toast once).
ALTER TABLE user_achievements ADD COLUMN IF NOT EXISTS seen_at TIMESTAMP WITHOUT TIME ZONE;
-- Badges earned before this migration never toast.
UPDATE user_achievements SET seen_at = earned_at WHERE seen_at IS NULL;

CREATE INDEX IF NOT EXISTS idx_user_achievements_unseen ON user_achievements (user_id) WHERE seen_at IS NULL;

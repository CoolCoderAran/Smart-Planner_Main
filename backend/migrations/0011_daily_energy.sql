-- 0011_daily_energy: the level of energy that a student picked for today (backend/energy_api.py). Additive only.

-- One row per student, because only today counts: the next level replaces it, so there is no diary of how somebody felt.
CREATE TABLE IF NOT EXISTS daily_energy (
    user_id     BIGINT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    day         DATE NOT NULL,                  -- today in the student's time zone
    level       TEXT NOT NULL CHECK (level IN ('low', 'okay', 'high')),
    note        JSONB NOT NULL,                 -- what came of it, as the dashboard says it: {"head", "text"}
    revision_id BIGINT REFERENCES ai_revisions(id) ON DELETE SET NULL       -- takes it back; none if no block changed
);
CREATE INDEX IF NOT EXISTS idx_daily_energy_revision ON daily_energy (revision_id);

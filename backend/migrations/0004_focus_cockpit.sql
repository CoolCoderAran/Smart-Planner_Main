-- 0004_focus_cockpit: Focus Mode execution cockpit. Per-session telemetry, crash-safe heartbeats
-- and the post-session check-in. Additive only; existing rows keep working (all nullable or defaulted).

ALTER TABLE focus_sessions ADD COLUMN IF NOT EXISTS pause_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE focus_sessions ADD COLUMN IF NOT EXISTS est_minutes INTEGER;          -- task estimate at start
ALTER TABLE focus_sessions ADD COLUMN IF NOT EXISTS calibrated_minutes INTEGER;   -- velocity-calibrated at start
ALTER TABLE focus_sessions ADD COLUMN IF NOT EXISTS time_bucket TEXT;             -- morning|afternoon|evening|night
ALTER TABLE focus_sessions ADD COLUMN IF NOT EXISTS extended_minutes INTEGER NOT NULL DEFAULT 0;
ALTER TABLE focus_sessions ADD COLUMN IF NOT EXISTS last_heartbeat_at TIMESTAMP WITHOUT TIME ZONE;
ALTER TABLE focus_sessions ADD COLUMN IF NOT EXISTS client_active_seconds INTEGER;
-- Post-session check-in: done | progress | followup (completed sessions), abandoned (abandon).
ALTER TABLE focus_sessions ADD COLUMN IF NOT EXISTS outcome TEXT;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'focus_sessions_outcome_check') THEN
        ALTER TABLE focus_sessions ADD CONSTRAINT focus_sessions_outcome_check
            CHECK (outcome IS NULL OR outcome IN ('done', 'progress', 'followup', 'abandoned'));
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'focus_sessions_pause_count_check') THEN
        ALTER TABLE focus_sessions ADD CONSTRAINT focus_sessions_pause_count_check CHECK (pause_count >= 0);
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS idx_focus_sessions_task ON focus_sessions (user_id, task_id) WHERE task_id IS NOT NULL;

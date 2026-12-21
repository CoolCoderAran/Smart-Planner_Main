-- 0002_planner_recurrence_order: Planner quick-add recurrence ("every mon/wed") and manual
-- drag-and-drop order. Additive and nullable, so every existing query and row is unaffected.

ALTER TABLE planner_tasks ADD COLUMN IF NOT EXISTS recurrence TEXT;
ALTER TABLE planner_tasks ADD COLUMN IF NOT EXISTS sort_order INTEGER;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'planner_tasks_recurrence_check') THEN
        ALTER TABLE planner_tasks ADD CONSTRAINT planner_tasks_recurrence_check CHECK (
            recurrence IS NULL
            OR recurrence ~ '^(daily|weekly:(mon|tue|wed|thu|fri|sat|sun)(,(mon|tue|wed|thu|fri|sat|sun)){0,6})$'
        );
    END IF;
END
$$;

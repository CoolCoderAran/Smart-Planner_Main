-- 0012_calendar_repairs: puts right what two faults of the calendar left behind. Changes marks only, no row is lost.

-- Every event from Google used to become a planner task as well, each single class of a weekly timetable too: hundreds of tasks
-- that nobody had written. Whichever the student never touched goes out of sight. One that was completed, edited, moved, divided
-- into steps, studied for or planned with is the student's own by now and stays.
-- (They are only marked: is_deleted = 1, subject = 'Google Calendar' and updated_at = created_at finds them again.)
UPDATE planner_tasks t SET is_deleted = 1
 WHERE t.subject = 'Google Calendar' AND t.is_deleted = 0 AND t.completed = 0 AND t.updated_at = t.created_at
   AND EXISTS (SELECT 1 FROM events e WHERE e.planner_task_id = t.id AND e.source = 'google')
   AND NOT EXISTS (SELECT 1 FROM planner_tasks step WHERE step.parent_id = t.id)
   AND NOT EXISTS (SELECT 1 FROM focus_sessions f WHERE f.task_id = t.id)
   AND NOT EXISTS (SELECT 1 FROM fsrs_states s WHERE s.task_id = t.id)
   AND NOT EXISTS (SELECT 1 FROM task_dependencies d WHERE t.id IN (d.task_id, d.depends_on_task_id));

-- An uploaded .ics file has no link to refresh from. Trying that anyway marked it as broken; there was nothing wrong with it.
UPDATE calendar_connections SET status = 'connected', last_error = NULL, last_error_at = NULL
 WHERE provider = 'ics' AND source_url_enc IS NULL AND status <> 'connected';

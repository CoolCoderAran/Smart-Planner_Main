-- 0006_foreign_key_indexes: PostgreSQL doesn't index the referring side of a foreign key by itself.
-- Our other indexes start with user_id, which the check behind a DELETE doesn't know, so deleting a
-- task, a calendar connection or an account read whole tables once per deleted row. Signing in did
-- the same with users, because e-mail addresses are compared in lower case.

CREATE INDEX IF NOT EXISTS idx_events_task ON events (planner_task_id) WHERE planner_task_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_events_connection ON events (connection_id) WHERE connection_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_focus_sessions_by_task ON focus_sessions (task_id) WHERE task_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_task_deps_prerequisite ON task_dependencies (depends_on_task_id);
CREATE INDEX IF NOT EXISTS idx_sync_history_connection ON sync_history (connection_id);
CREATE INDEX IF NOT EXISTS idx_chat_messages_user ON chat_messages (user_id);
CREATE INDEX IF NOT EXISTS idx_users_email_lower ON users (lower(email));

"""Stored XSS: markup in every text column a student, a synced calendar or the AI can fill, then every page and panel that
shows it, in a real browser (tests/e2e/xss.e2e.js)."""
import json
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from werkzeug.security import generate_password_hash

from support.node import E2E, checks_from, run_node

EVIL = """'"><img data-xss src=x onerror="window.__xss=1"><svg data-xss onload="window.__xss=1"></svg><script data-xss>window.__xss=1</script>"""


@pytest.mark.slow
def test_no_stored_text_ever_becomes_markup(node, playwright_node, live_server, sql):
    email, password = f"xss-{uuid.uuid4().hex[:8]}@e2e.test", "Str0ng-Passw0rd!"
    now = datetime.now(timezone.utc)

    def at(hours):
        return (now + timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")

    uid = sql.insert("users", username=f"x{uuid.uuid4().hex[:8]}", email=email, password_hash=generate_password_hash(password),
                     display_name=EVIL, focus_notes=EVIL, timezone="America/New_York", onboarding_completed=True, email_verified=True)
    due = (now + timedelta(days=1)).date().isoformat()
    task = sql.insert("planner_tasks", user_id=uid, title=EVIL, subject=EVIL[:100], notes=EVIL, due_date=due, due_time="17:00", estimated_minutes=60)
    sub = sql.insert("planner_tasks", user_id=uid, title=EVIL, subject=EVIL[:100], parent_id=task, estimated_minutes=30)
    before = sql.insert("planner_tasks", user_id=uid, title=EVIL, subject=EVIL[:100], due_date=due, estimated_minutes=30)
    sql("INSERT INTO task_dependencies (user_id, task_id, depends_on_task_id) VALUES (%s, %s, %s)", uid, sub, before)
    google = sql.insert("calendar_connections", user_id=uid, provider="google", display_name=EVIL, account_label=EVIL,
                        status="error", last_error=EVIL, can_write=True)
    for hours, extra in ((1, {}), (2, {"sync_status": "conflict", "conflict_note": EVIL}), (3, {"sync_status": "error", "sync_error": EVIL})):
        sql.insert("events", user_id=uid, title=EVIL, description=EVIL, location=EVIL, category=EVIL, start_time=at(hours),
                   end_time=at(hours + 1), connection_id=google, provider="google", external_id=f"e{hours}", **extra)
    days = [(now + timedelta(days=d)).date().isoformat() for d in (-2, 3)]       # in every calendar view, whatever the time is
    sql.insert("events", user_id=uid, title=EVIL, start_time=days[0], end_time=days[1], is_all_day=1)
    sql("INSERT INTO sync_history (user_id, connection_id, provider, status, error, started_at) VALUES (%s, %s, 'google', 'error', %s, now())",
        uid, google, EVIL)
    # Rule names can't carry markup (a CHECK in migration 0001), but the sentence and the Lisp strings can.
    sql.insert("symbolic_rules", user_id=uid, name="calm", kind="soft", source_nl=EVIL,
               lisp_code='(defrule calm :soft (task) (if (string= (task-title task) "<svg data-xss onload=window.__xss=1>") 1 0.5))')
    sql.insert("focus_sessions", user_id=uid, task_id=task, status="completed", duration_minutes=40, note=EVIL,
               started_at=at(-3), completed_at=at(-2))
    thread = sql.insert("chat_threads", user_id=uid, title=EVIL)
    block = {"task_id": task, "title": EVIL, "start_time": at(4).replace(" ", "T"), "end_time": at(5).replace(" ", "T"), "reason": EVIL}
    reply = {"message": EVIL, "suggested_actions": [EVIL], "proposed_schedule": [block],
             "proposed_tasks": [{"title": EVIL, "subject": EVIL, "due_date": due, "estimated_minutes": 30, "priority": 1, "notes": EVIL}]}
    sql("INSERT INTO chat_messages (thread_id, user_id, role, content) VALUES (%s, %s, 'user', %s)", thread, uid, EVIL)
    sql("INSERT INTO chat_messages (thread_id, user_id, role, content, payload) VALUES (%s, %s, 'assistant', %s, %s)",
        thread, uid, EVIL, json.dumps(reply))
    sql.insert("ai_revisions", user_id=uid, kind="rebalance", summary=EVIL)
    sql("DELETE FROM auth_throttle")

    code, stdout, stderr = run_node(node, os.path.join(E2E, "xss.e2e.js"), [live_server, email, password, task],
                                    env=playwright_node, timeout=200)
    passed, failed = checks_from(stdout)
    assert code == 0 and not failed, "\n".join(failed) + "\n" + stderr[-1500:]
    assert len(passed) >= 45, f"only {len(passed)} checks ran:\n{stdout[-1500:]}"

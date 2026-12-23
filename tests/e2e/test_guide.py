"""The welcome steps, the ``?`` window and /docs in a real headless browser (tests/e2e/guide.e2e.js), then the same
from the database side."""
import os
import uuid

import pytest

from support.node import E2E, checks_from, run_node


@pytest.mark.slow
def test_welcome_shortcuts_and_docs_with_the_keyboard(node, playwright_node, live_server, sql):
    sql("DELETE FROM auth_throttle")
    email = f"guide-{uuid.uuid4().hex[:8]}@e2e.test"
    code, stdout, stderr = run_node(node, os.path.join(E2E, "guide.e2e.js"), [live_server, email, "Str0ng-Passw0rd!"],
                                    env=playwright_node, timeout=180)
    passed, failed = checks_from(stdout)
    assert code == 0 and not failed, "\n".join(failed) + "\n" + stderr[-1500:]
    assert len(passed) >= 75, f"only {len(passed)} checks ran:\n{stdout[-1500:]}"

    user = sql.one("SELECT id, onboarding_completed, study_mode, has_sample_data, timezone FROM users WHERE email = %s", email)
    uid = user.pop("id")
    assert user == {"onboarding_completed": True, "study_mode": "daily_flow", "has_sample_data": False, "timezone": "Asia/Tokyo"}
    assert [r["name"] for r in sql("SELECT name FROM symbolic_rules WHERE user_id = %s ORDER BY id", uid)] == ["no-late-math", "rest-after-exams"]
    first = sql.one("SELECT title, subject, priority, due_time, estimated_minutes, is_sample FROM planner_tasks WHERE user_id = %s ORDER BY id LIMIT 1", uid)
    assert first == {"title": "Is it due? Physics worksheet", "subject": "Physics", "priority": 2, "due_time": "16:00",
                     "estimated_minutes": 30, "is_sample": False}

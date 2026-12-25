"""A new student's first visit in a real headless browser (tests/e2e/first_run.e2e.js): the sample semester brings every
page to life, and clearing it leaves only what the student added."""
import os
import uuid

import pytest

from support.node import E2E, checks_from, run_node


@pytest.mark.slow
def test_a_new_student_looks_around_and_starts_fresh(node, playwright_node, live_server, sql):
    sql("DELETE FROM auth_throttle")
    email = f"first-{uuid.uuid4().hex[:8]}@e2e.test"
    code, stdout, stderr = run_node(node, os.path.join(E2E, "first_run.e2e.js"), [live_server, email, "Str0ng-Passw0rd!"],
                                    env=playwright_node, timeout=180)
    passed, failed = checks_from(stdout)
    assert code == 0 and not failed, "\n".join(failed) + "\n" + stderr[-1500:]
    assert len(passed) >= 38, f"only {len(passed)} checks ran:\n{stdout[-1500:]}"

    uid = sql.scalar("SELECT id FROM users WHERE email = %s", email)
    assert sql("SELECT title FROM events WHERE user_id = %s", uid) == [{"title": "Pick up the printouts"}]
    for table in ("planner_tasks", "focus_sessions", "symbolic_rules", "fsrs_states"):
        assert sql.scalar(f"SELECT COUNT(*) FROM {table} WHERE user_id = %s", uid) == 0, table

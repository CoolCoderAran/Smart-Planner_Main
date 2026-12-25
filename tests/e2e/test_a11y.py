"""Accessibility and small screens in a real headless browser (tests/e2e/a11y.e2e.js): layout at three sizes, contrast and
focus rings in all four themes, everything by touch, everything by keyboard. The pages have a sample semester in them."""
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from werkzeug.security import generate_password_hash

import db
import sample_seeder
from support.node import E2E, checks_from, run_node

PASSWORD = "Str0ng-Passw0rd!"


@pytest.fixture(scope="module")
def students(app, sql):
    """The e-mail addresses of a student with a full semester and of one who has just signed up."""
    def make(local, **cols):
        email = f"{local}-{uuid.uuid4().hex[:8]}@e2e.test"
        return email, sql.insert("users", username=email.split("@")[0].replace("-", ""), email=email, timezone="America/New_York",
                                 password_hash=generate_password_hash(PASSWORD), email_verified=True, **cols)
    student, uid = make("student", onboarding_completed=True, study_mode="balanced")
    with db.get_pool().connection() as conn:
        sample_seeder.seed_sample_week(uid, "balanced", conn=conn, semester=True)
    now = datetime.now(timezone.utc)                # and a last week of their own, with a few things left over
    for days in 8, 9, 11, 12:
        when = now - timedelta(days=days)
        sql.insert("planner_tasks", user_id=uid, title=f"Finished {days} days ago", completed=1, completed_at=when)
        sql.insert("focus_sessions", user_id=uid, status="completed", duration_minutes=50, started_at=when, completed_at=when)
        sql.insert("planner_tasks", user_id=uid, title=f"Left over for {days} days, with a title that needs some room", subject="AP Chemistry",
                   due_date=when.date().isoformat(), due_time="17:00")
    return student, make("newcomer")[0]


@pytest.mark.slow
@pytest.mark.parametrize("mode, checks", [("viewports", 69), ("themes", 216), ("touch", 66), ("keyboard", 46)])
def test_every_key_page(node, playwright_node, live_server, sql, students, mode, checks):
    sql("DELETE FROM auth_throttle")
    code, stdout, stderr = run_node(node, os.path.join(E2E, "a11y.e2e.js"), [mode, live_server, *students, PASSWORD], env=playwright_node, timeout=330)
    passed, failed = checks_from(stdout)
    assert code == 0 and not failed, "\n".join(failed) + "\n" + stderr[-1500:]
    assert len(passed) >= checks, f"only {len(passed)} checks ran:\n{stdout[-1500:]}"

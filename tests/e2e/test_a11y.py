"""Accessibility and small screens in a real headless browser (tests/e2e/a11y.e2e.js): layout at three sizes, contrast and
focus rings in all four themes, everything by touch, everything by keyboard. The pages have a sample semester in them."""
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from werkzeug.security import generate_password_hash

import db
import sample_seeder
from support.clock import noon_zone
from support.node import E2E, checks_from, run_node

PASSWORD = "Str0ng-Passw0rd!"


@pytest.fixture(scope="module")
def students(app, sql, seed, login):
    """The e-mail addresses of a student with a full semester, of one who has just signed up and of one who has picked a low day."""
    def make(local, zone="America/New_York", **cols):
        email = f"{local}-{uuid.uuid4().hex[:8]}@e2e.test"
        return email, sql.insert("users", username=email.split("@")[0].replace("-", ""), email=email, timezone=zone,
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
    tired, uid = make("tired", noon_zone(), onboarding_completed=True, study_mode="balanced")
    for title, start, minutes in ("Vocabulary", 3, 20), ("Essay, with a title that needs some room", 5, 50):
        when = now + timedelta(hours=start)
        seed.event(uid, f"Study: {title}", when, when + timedelta(minutes=minutes), source="ai",
                   planner_task_id=seed.task(uid, title, estimated_minutes=minutes, due_date=(now + timedelta(days=5)).date().isoformat()))
    assert login(uid).post("/api/energy", json={"level": "low"}).get_json()["energy"]["undo"]
    return student, make("newcomer")[0], tired


@pytest.mark.slow
@pytest.mark.parametrize("mode, checks", [("viewports", 78), ("themes", 240), ("touch", 72), ("keyboard", 46)])
def test_every_key_page(node, playwright_node, live_server, sql, students, mode, checks):
    sql("DELETE FROM auth_throttle")
    code, stdout, stderr = run_node(node, os.path.join(E2E, "a11y.e2e.js"), [mode, live_server, *students, PASSWORD], env=playwright_node, timeout=330)
    passed, failed = checks_from(stdout)
    assert code == 0 and not failed, "\n".join(failed) + "\n" + stderr[-1500:]
    assert len(passed) >= checks, f"only {len(passed)} checks ran:\n{stdout[-1500:]}"

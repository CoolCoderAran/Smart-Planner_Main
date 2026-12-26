"""All 4 themes (incl. Midnight) x desktop 1440x900 / mobile 390x844 x every app page, in headless
Chromium against a live server with a realistic week of data (tests/e2e/themes.e2e.js runs once;
each theme/viewport pair is reported as its own test)."""
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from werkzeug.security import generate_password_hash

import db
import password_reset
from support.node import E2E, checks_from, run_node

THEMES = ["obsidian", "modern", "glass", "midnight"]
VIEWPORTS = ["desktop", "mobile"]
PAGES = ["/dashboard", "/planner", "/calendar", "/focus", "/ai", "/analytics", "/settings", "/docs", "/weekly-reset", "/forgot-password", "/reset-password"]


@pytest.fixture(scope="module")
def matrix(node, playwright_node, live_server, sql):
    email = f"themes-{uuid.uuid4().hex[:8]}@e2e.test"
    password = "Str0ng-Passw0rd!"
    uid = sql.insert("users", username=f"themes{uuid.uuid4().hex[:6]}", email=email, password_hash=generate_password_hash(password),
                     timezone="America/New_York", onboarding_completed=True, email_verified=True)
    now = datetime.now(timezone.utc)
    for i, (title, subject) in enumerate([("Organic chemistry problem set with a long descriptive title that wraps", "Chem"),
                                          ("Essay draft", "History"), ("Calc FRQ", "Calc"), ("Spanish vocab", "Spanish")]):
        tid = sql.insert("planner_tasks", user_id=uid, title=title, subject=subject, estimated_minutes=60 + 15 * i, priority=1 + i % 3,
                         due_date=(now + timedelta(days=i)).date().isoformat(), due_time="17:00")
        start = (now - timedelta(days=i + 1)).replace(hour=14, minute=0, second=0, microsecond=0)
        sql.insert("focus_sessions", user_id=uid, task_id=tid, status="completed", duration_minutes=40 + 5 * i,
                   started_at=start.strftime("%Y-%m-%d %H:%M:%S"), completed_at=(start + timedelta(minutes=45)).strftime("%Y-%m-%d %H:%M:%S"))
        ev_start = (now + timedelta(days=i)).replace(hour=15, minute=0, second=0, microsecond=0)
        sql.insert("events", user_id=uid, title=f"Lecture {i} — Room 2{i}", start_time=ev_start.strftime("%Y-%m-%d %H:%M:%S"),
                   end_time=(ev_start + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S"))
    sql("DELETE FROM auth_throttle")
    with db.get_pool().connection() as conn:
        reset = f"/reset-password/{password_reset.issue(conn, email)}"
    code, stdout, stderr = run_node(node, os.path.join(E2E, "themes.e2e.js"), [live_server, email, password, reset], env=playwright_node,
                                    timeout=420)
    passed, failed = checks_from(stdout)
    return {"code": code, "passed": passed, "failed": failed, "stderr": stderr, "stdout": stdout}


@pytest.mark.slow
@pytest.mark.parametrize("viewport", VIEWPORTS)
@pytest.mark.parametrize("theme", THEMES)
def test_every_page_in_this_theme_and_viewport(matrix, theme, viewport):
    prefix = f"{theme} {viewport}"
    mine_failed = [f for f in matrix["failed"] if f[5:].startswith((prefix, f"{viewport}:")) or ": matrix ran" in f]
    mine_passed = [p for p in matrix["passed"] if p.startswith(prefix)]
    assert not mine_failed, "\n".join(mine_failed)
    assert len(mine_passed) == 2 + 4 * len(PAGES), (len(mine_passed), matrix["stdout"][-1200:])

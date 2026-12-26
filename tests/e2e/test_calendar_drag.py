"""Dragging events to another time in a real headless browser (tests/e2e/calendar_drag.e2e.js)."""
import os
import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from werkzeug.security import generate_password_hash

from support.clock import noon_zone
from support.node import E2E, checks_from, run_node

PASSWORD = "Str0ng-Passw0rd!"


@pytest.mark.slow
def test_an_event_goes_where_it_is_dragged_unless_something_else_is_there(node, playwright_node, live_server, sql):
    sql("DELETE FROM auth_throttle")
    email, zone = f"drag-{uuid.uuid4().hex[:8]}@e2e.test", noon_zone()
    uid = sql.insert("users", username=email.split("@")[0], email=email, timezone=zone, password_hash=generate_password_hash(PASSWORD),
                     email_verified=True, onboarding_completed=True)
    today = datetime.now(ZoneInfo(zone)).replace(hour=0, minute=0, second=0, microsecond=0)
    sunday = today + timedelta(days=7 - (today.weekday() + 1) % 7)                       # of next week: nothing in it is over yet

    def event(title, day, hour, hours=1, **cols):
        start = (sunday + timedelta(days=day, hours=hour)).astimezone(timezone.utc)
        return sql.insert("events", user_id=uid, title=title, start_time=start.strftime("%Y-%m-%d %H:%M:%S"),
                          end_time=(start + timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S"), **cols)

    def calendar(name, **cols):
        return sql.insert("calendar_connections", user_id=uid, provider="ics", external_calendar_id=name, display_name=name, **cols)
    essay = sql.insert("planner_tasks", user_id=uid, title="Essay", estimated_minutes=60, due_date=(sunday + timedelta(days=6)).date().isoformat())
    sql.insert("planner_tasks", user_id=uid, title="Homework", due_date=(sunday + timedelta(days=4)).date().isoformat(), due_time="15:00")
    block = event("Study: Essay", 2, 10, source="ai", planner_task_id=essay)
    event("Biology", 3, 10)
    event("Hidden", 3, 14, provider="ics", connection_id=calendar("Hidden", is_visible=False))
    event("School trip", 4, 10, provider="ics", connection_id=calendar("School"))
    event("Night shift", 5, 22, 8)

    code, stdout, stderr = run_node(node, os.path.join(E2E, "calendar_drag.e2e.js"), [live_server, email, PASSWORD], env=playwright_node, timeout=130)
    passed, failed = checks_from(stdout)
    assert code == 0 and not failed, "\n".join(failed) + "\n" + stderr[-1500:]
    assert len(passed) >= 27, f"only {len(passed)} checks ran:\n{stdout[-1500:]}"
    noon = (sunday + timedelta(days=2, hours=12)).astimezone(timezone.utc)
    assert sql.one("SELECT start_time, planner_task_id FROM events WHERE id = %s", block) == {
        "start_time": noon.strftime("%Y-%m-%d %H:%M:%S"), "planner_task_id": essay}

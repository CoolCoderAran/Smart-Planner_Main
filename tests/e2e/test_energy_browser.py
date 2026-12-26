"""The dashboard's cards, its side panel and today's energy in a real headless browser (tests/e2e/energy.e2e.js)."""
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
def test_one_tap_plans_the_day(node, playwright_node, live_server, sql):
    sql("DELETE FROM auth_throttle")
    email, zone = f"energy-{uuid.uuid4().hex[:8]}@e2e.test", noon_zone()
    uid = sql.insert("users", username=email.split("@")[0], email=email, timezone=zone, password_hash=generate_password_hash(PASSWORD),
                     email_verified=True, onboarding_completed=True, study_mode="balanced")
    today = datetime.now(ZoneInfo(zone)).replace(minute=0, second=0, microsecond=0)

    def task(title, minutes, **cols):
        return sql.insert("planner_tasks", user_id=uid, title=title, estimated_minutes=minutes, due_date=(today + timedelta(days=6)).date().isoformat(), **cols)
    for title, minutes, hour in (("Vocabulary", 15, 14), ("Reading", 20, 15), ("Essay", 45, 16)):
        start = today.replace(hour=hour).astimezone(timezone.utc)
        sql.insert("events", user_id=uid, title=f"Study: {title}", source="ai", planner_task_id=task(title, minutes),
                   start_time=start.strftime("%Y-%m-%d %H:%M:%S"), end_time=(start + timedelta(minutes=minutes)).strftime("%Y-%m-%d %H:%M:%S"))
    task("Statistics", 180, priority=1)
    code, stdout, stderr = run_node(node, os.path.join(E2E, "energy.e2e.js"), [live_server, email, PASSWORD], env=playwright_node, timeout=130)
    passed, failed = checks_from(stdout)
    assert code == 0 and not failed, "\n".join(failed) + "\n" + stderr[-1500:]
    assert len(passed) >= 22, f"only {len(passed)} checks ran:\n{stdout[-1500:]}"
    assert sql("SELECT level FROM daily_energy WHERE user_id = %s", uid) == [{"level": "high"}]

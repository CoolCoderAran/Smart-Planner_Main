"""The Analytics page and its card about the week ahead in a real headless browser (tests/e2e/analytics.e2e.js)."""
import os
import uuid
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from werkzeug.security import generate_password_hash

from support.clock import noon_zone
from support.node import E2E, checks_from, run_node

PASSWORD = "Str0ng-Passw0rd!"


@pytest.mark.slow
def test_analytics_has_no_hole_and_leads_on(node, playwright_node, live_server, sql):
    sql("DELETE FROM auth_throttle")
    zone, emails, users = noon_zone(), {}, {}
    for who in ("empty", "busy"):
        emails[who] = f"an-{who}-{uuid.uuid4().hex[:8]}@e2e.test"
        users[who] = sql.insert("users", username=emails[who].split("@")[0], email=emails[who], timezone=zone, password_hash=generate_password_hash(PASSWORD),
                                email_verified=True, onboarding_completed=True)
    today = datetime.now(ZoneInfo(zone)).date()
    for title, minutes, days, due_time in (("Essay", 120, 3, "17:00"), ("Algebra worksheet with a really long name that somebody typed in a hurry", 45, 2, None)):
        sql.insert("planner_tasks", user_id=users["busy"], title=title, estimated_minutes=minutes, due_date=(today + timedelta(days=days)).isoformat(), due_time=due_time)
    code, stdout, stderr = run_node(node, os.path.join(E2E, "analytics.e2e.js"), [live_server, PASSWORD, emails["empty"], emails["busy"]], env=playwright_node, timeout=130)
    passed, failed = checks_from(stdout)
    assert code == 0 and not failed, "\n".join(failed) + "\n" + stderr[-1500:]
    assert len(passed) >= 20, f"only {len(passed)} checks ran:\n{stdout[-1500:]}"

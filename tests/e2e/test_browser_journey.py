"""The full student journey in a real headless browser (tests/e2e/journey.e2e.js) against a live
server, then the same journey verified from the database side."""
import os
import uuid

import pytest

import ai
import milestones
import rules_api
from support.fakes import completion, delta
from support.node import E2E, checks_from, run_node
from support.samples import RULES


def _fake_model(**kw):
    """One fake model for every Structured Outputs schema the journey can touch."""
    fmt = kw["response_format"]
    if fmt is rules_api.RuleCompileReply:
        draft = rules_api.RuleDraft(name="no-late-math", kind="hard", summary="No math after 7 PM.", lisp_code=RULES["no_late_math"])
        return completion(parsed=rules_api.RuleCompileReply(rules=[draft], unsupported=[]))
    if fmt is ai.TerraReply:
        return completion(parsed=ai.TerraReply(message="ok", suggested_actions=[], proposed_schedule=[], proposed_tasks=None))
    return completion(parsed=None)


@pytest.mark.slow
def test_a_student_signs_up_plans_focuses_rescues_and_reviews_progress(node, playwright_node, live_server, use_ai, sql):
    fresh = ai.TerraReply(message="A fresh start.", suggested_actions=[], proposed_schedule=[], proposed_tasks=None)
    use_ai(parse_fn=_fake_model, stream_events=[delta('{"message":"A fresh start."')], stream_final=completion(parsed=fresh))
    sql("DELETE FROM auth_throttle")
    email = f"journey-{uuid.uuid4().hex[:8]}@e2e.test"
    code, stdout, stderr = run_node(node, os.path.join(E2E, "journey.e2e.js"), [live_server, email, "Str0ng-Passw0rd!"],
                                    env=playwright_node, timeout=300)
    passed, failed = checks_from(stdout)
    assert code == 0 and not failed, "\n".join(failed) + "\n" + stderr[-1500:]
    assert len(passed) >= 99, f"only {len(passed)} checks ran:\n{stdout[-1500:]}"

    uid = sql.scalar("SELECT id FROM users WHERE email = %s", email)
    assert sql.scalar("SELECT onboarding_completed FROM users WHERE id = %s", uid) is True
    calc = sql.one("SELECT priority, due_time, estimated_minutes FROM planner_tasks WHERE user_id = %s AND title = 'Calc problem set'", uid)
    assert calc == {"priority": 1, "due_time": "17:00", "estimated_minutes": 45}
    dashboard, planner = sql("""SELECT title, subject, priority, due_date, due_time, estimated_minutes, notes, recurrence FROM planner_tasks
                                 WHERE user_id = %s AND title LIKE 'Return the calculator%%' ORDER BY id""", uid)           # one line, typed into both bars
    assert dashboard == planner and (planner["subject"], planner["priority"], planner["due_time"], planner["estimated_minutes"]) == ("Calc", 1, "16:00", 10)
    assert sql("SELECT title, completed, is_deleted FROM planner_tasks WHERE user_id = %s AND title IN ('Old worksheet', 'Spare reading') ORDER BY title", uid) == \
        [{"title": "Old worksheet", "completed": 0, "is_deleted": 1}, {"title": "Spare reading", "completed": 1, "is_deleted": 0}]
    assert sql.one("SELECT kind, message, route FROM user_feedback WHERE user_id = %s", uid) == {"kind": "bug", "message": "The planner is n", "route": "/dashboard"}
    assert {r["endpoint"] for r in sql("SELECT endpoint FROM ai_request_metrics WHERE user_id = %s AND endpoint LIKE 'milestone:%%'", uid)} == {
        "milestone:" + name for name in milestones.MILESTONES}
    assert sql.one("SELECT is_active FROM symbolic_rules WHERE user_id = %s AND name = 'no-late-math'", uid) == {"is_active": True}
    session = sql.one("SELECT status, outcome FROM focus_sessions WHERE user_id = %s ORDER BY id DESC LIMIT 1", uid)
    assert session == {"status": "completed", "outcome": "progress"}
    assert sql.scalar("SELECT last_rating FROM fsrs_states WHERE user_id = %s", uid) == 3                     # Good
    assert sql.scalar("SELECT COUNT(*) FROM ai_revisions WHERE user_id = %s AND kind = 'rescue'", uid) == 2                 # (one was undone)
    assert sql.scalar("SELECT COUNT(*) FROM events WHERE user_id = %s AND is_deleted = 0 AND source <> 'calendar'", uid) > 0

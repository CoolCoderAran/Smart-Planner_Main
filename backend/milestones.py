"""The first times that show whether Syllabix is any use to a new student.

At most one row per account and milestone in ``ai_request_metrics``, the telemetry table that is there anyway: the account's
number, the milestone and when. Never what was typed, never an address, a device or a page, and it leaves our database for
nobody. Rows go with the account. Sample data, imported calendars and tasks that repeat by themselves don't count, and
neither do guests of the demo.

How many students get how far (README, "Feedback and the funnel"):
    SELECT endpoint, count(*) FROM ai_request_metrics WHERE endpoint LIKE 'milestone:%' GROUP BY endpoint
"""
import logging

PREFIX = "milestone:"
MILESTONES = ("onboarding_completed", "first_task", "first_rule", "first_focus_session", "first_rescue")


def reach(conn, user_id, milestone, status="ok"):
    """Note it, once. In the caller's transaction, so it is only there if what it stands for was saved too, and inside a
    savepoint, so that what it stands for is saved in any case."""
    assert milestone in MILESTONES, milestone
    try:
        with conn.transaction():
            conn.execute(
                """INSERT INTO ai_request_metrics (user_id, endpoint, status)
                   SELECT id, %s, %s FROM users WHERE id = %s AND NOT is_demo
                   ON CONFLICT (user_id, endpoint) WHERE endpoint LIKE 'milestone:%%' DO NOTHING""",
                (PREFIX + milestone, status, user_id))
    except Exception:  # noqa: BLE001 - telemetry must never break the caller
        logging.getLogger("syllabix.milestones").exception("Could not note a milestone")

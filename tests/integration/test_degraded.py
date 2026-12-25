"""One part of a page fails, the rest still works. The failures are real: PostgreSQL cancels the query (fixture
``times_out``) or refuses the write (``refuses_writes``), so the transaction is aborted, and each test also shows that
the request goes on from a clean one. Where the failed part is all there is, the answer is a clean error."""
import json
import re
from datetime import datetime, timedelta, timezone

import pytest

import planner_view
import sample_seeder
from support.clock import noon_zone
from support.samples import RULES

NOW, HERE = datetime.now(timezone.utc), noon_zone()

WEEK_EVENTS = "SELECT id, title, start_time, end_time, is_all_day, category"       # dashboard_data.build
PREFERENCES = "SELECT username, email, display_name, default_focus_mins"            # settings_store.get_settings
RULE_QUERY = "WHERE user_id = %s AND is_active ORDER BY priority DESC"              # rules_api.active_rules
VELOCITY = "FROM user_velocity_profiles"                                            # telemetry_engine.get_profile
VISIBLE_EVENTS = "e.is_all_day, e.source, e.transparency"                           # scheduling_data.VISIBLE_EVENT_SQL
BADGES = "SELECT id, requirement_type, requirement_value FROM achievements"
MASTERY = "duration_minutes, pause_count, total_paused_seconds, calibrated_minutes"  # achievements.collect_mastery_stats


def utc(moment):
    return moment.strftime("%Y-%m-%d %H:%M:%S")


@pytest.fixture
def student(make_client, seed):
    """Somebody with one task that has a study block right now."""
    c = make_client(HERE)
    c.essay = seed.task(c.user_id, "Essay", estimated_minutes=60, priority=1, subject="English",
                        due_date=(NOW + timedelta(days=2)).date().isoformat(), due_time="17:00")
    seed.event(c.user_id, "Study: Essay", utc(NOW - timedelta(minutes=5)), utc(NOW + timedelta(minutes=55)), source="ai",
               planner_task_id=c.essay)
    return c


@pytest.fixture
def session(student):
    return student.post("/focus/start", json={"task_id": student.essay, "mode": "countdown", "planned_minutes": 45}).get_json()["session_id"]


def add_rule(c, name):
    r = c.post("/api/rules", json={"lisp_code": RULES[name]})
    assert r.status_code == 201, r.get_json()


# --------------------------------------------------------------------------- dashboard and page frame
def test_the_dashboard_without_its_schedule(student, sql, times_out, caplog):
    sql("UPDATE users SET onboarding_completed = FALSE WHERE id = %s", student.user_id)
    times_out(WEEK_EVENTS)
    r = student.raw.get("/dashboard")
    page = r.get_data(as_text=True)
    assert r.status_code == 200 and "Could not build dashboard workspace data" in caplog.text
    assert 'aria-label="Start with “Essay”"' in page and "Planned for now" in page          # the task to start with is still there
    assert "We couldn’t load your schedule just now." in page and "Plan my week" in page
    assert 'data-required="true"' in page and "/resend-verification" in page               # and so is what comes later: the welcome steps, the banner


def test_the_dashboard_without_a_task_to_start_with(student, times_out, caplog):
    times_out("SELECT task_id, depends_on_task_id FROM task_dependencies")
    r = student.raw.get("/dashboard")
    page = r.get_data(as_text=True)
    assert r.status_code == 200 and "Could not pick the task to start with" in caplog.text
    assert 'id="startWith"' not in page and "Study: Essay" in page                         # nothing, rather than "Nothing to do"


def test_the_dashboard_whose_bar_knows_neither_courses_nor_tasks(student, times_out, caplog):
    times_out("SELECT id, title FROM planner_tasks")
    r = student.raw.get("/dashboard")
    page = r.get_data(as_text=True)
    assert r.status_code == 200 and "Could not load what the add bar has to know" in caplog.text
    bar = json.loads(re.search(r'id="parseContext">(.*?)</script>', page, re.S).group(1))
    assert bar == {"courses": [], "tasks": [], "semester_start": None, "utc_offset": bar["utc_offset"]}     # dates, times and lengths are read all the same
    assert 'aria-label="Start with “Essay”"' in page and "Study: Essay" in page


def test_the_dashboard_without_knowing_whether_the_address_is_verified(student, times_out):
    def asks_to_verify():
        r = student.raw.get("/dashboard")
        assert r.status_code == 200
        return "/resend-verification" in r.get_data(as_text=True)
    assert asks_to_verify()
    times_out("SELECT email, email_verified FROM users")
    assert not asks_to_verify()


def test_a_page_without_the_students_preferences_looks_as_this_browser_did_last(student, times_out, caplog):
    student.post("/api/settings", json={"changes": {"theme": "glass"}})
    assert 'data-theme="glass"' in student.raw.get("/docs").get_data(as_text=True)
    times_out(PREFERENCES)
    r = student.raw.get("/docs")
    assert r.status_code == 200 and 'data-theme=""' in r.get_data(as_text=True)                # then theme-boot.js decides
    assert "Could not load user preferences for request" in caplog.text


# --------------------------------------------------------------------------- planner
def test_the_planner_without_the_learned_pace(student, times_out):
    times_out(VELOCITY)
    view = student.get("/planner/view").get_json()
    assert view["sustainable_source"] == "default" and view["sustainable_daily_minutes"] == 180      # 3/4 of the 240 allowed
    assert student.raw.get("/planner").status_code == 200


def test_the_details_of_a_task_without_its_rules(student, times_out, caplog):
    add_rule(student, "anything_goes")
    times_out(RULE_QUERY)
    r = student.get(f"/planner/task/{student.essay}/details")
    assert r.status_code == 200, "a rule query that times out takes the whole panel down"
    body = r.get_json()
    assert body["rules"] == body["rule_warnings"] == [] and "Rule context failed" in caplog.text
    assert body["task"]["title"] == "Essay" and len(body["blocks"]) == 1 and body["calibration"]["estimate"] == 60


def test_the_details_of_a_task_without_pace_and_memory(student, times_out, caplog):
    times_out("FROM fsrs_states")
    body = student.get(f"/planner/task/{student.essay}/details").get_json()
    assert body["memory"] is None and body["blocks"][0]["title"] == "Essay" and "Cognitive details failed" in caplog.text


@pytest.mark.parametrize("query, message", [(BADGES, "Achievement evaluation failed after planner action"), (MASTERY, "Mastery evaluation failed")])
def test_ticking_a_task_off_without_the_badges(student, sql, times_out, caplog, query, message):
    times_out(query)
    r = student.post(f"/planner/toggle/{student.essay}")
    assert r.status_code == 200 and message in caplog.text
    assert sql.scalar("SELECT completed FROM planner_tasks WHERE id = %s", student.essay) == 1


def test_the_ordinary_badges_do_not_depend_on_the_mastery_badges(student, sql, session, times_out):
    times_out(MASTERY)
    student.post("/focus/complete", json={"session_id": session})
    assert sql.scalar("SELECT COUNT(*) FROM user_achievements WHERE user_id = %s", student.user_id) > 0


# --------------------------------------------------------------------------- focus
def test_the_focus_cockpit_without_its_rules(student, times_out, caplog):
    add_rule(student, "anything_goes")

    def why():
        r = student.get(f"/focus/cockpit?task_id={student.essay}")
        assert r.status_code == 200
        return r.get_json()["task"]["why"]
    assert "Respects anything-goes" in why()["chips"]
    times_out(RULE_QUERY)
    assert why()["chips"][0].startswith("Scheduled block until") and "Respects anything-goes" not in why()["chips"]
    assert why()["detail"] and "Rule context failed for the focus cockpit" in caplog.text


def test_the_focus_cockpit_without_its_explanation(student, monkeypatch, caplog):
    def broken(*_args, **_kw):
        raise KeyError("a bug of ours")
    monkeypatch.setattr(planner_view, "_placement_reasons", broken)
    why = student.get(f"/focus/cockpit?task_id={student.essay}").get_json()["task"]["why"]
    assert why["detail"] == [] and why["block"] and any(chip.startswith("Scheduled block until") for chip in why["chips"])
    assert "Placement reasons failed" in caplog.text


def test_a_heartbeat_and_an_extension_count_even_if_the_calendar_cannot_be_read(student, sql, session, times_out, caplog):
    times_out(VISIBLE_EVENTS)
    beat = student.post("/focus/heartbeat", json={"session_id": session, "active_seconds": 1}).get_json()
    more = student.post("/focus/extend", json={"session_id": session, "minutes": 15}).get_json()
    assert beat["success"] and beat["drift"] is None and more["success"] and more["drift"] is None
    row = sql.one("SELECT last_heartbeat_at, planned_minutes, extended_minutes FROM focus_sessions WHERE id = %s", session)
    assert row.pop("last_heartbeat_at") and row == {"planned_minutes": 60, "extended_minutes": 15}
    assert caplog.text.count("Drift check failed") == 2


def test_a_finished_session_earns_its_badge_even_if_the_pace_cannot_be_updated(student, sql, session, times_out):
    student.post("/focus/complete", json={"session_id": session})
    sql("DELETE FROM user_achievements WHERE user_id = %s", student.user_id)                # as if they had failed then
    times_out(VELOCITY, after=1)                                                            # the first one reads the pace before the check-in
    r = student.post("/focus/checkin", json={"session_id": session, "outcome": "done"})
    assert r.status_code == 200 and r.get_json()["velocity"]["after"] is None
    assert sql.scalar("SELECT count(*) FROM user_achievements WHERE user_id = %s", student.user_id) > 0


def test_a_finished_session_counts_even_if_badges_and_pace_cannot_be_updated(student, sql, session, times_out, caplog):
    times_out(BADGES)
    assert student.post("/focus/complete", json={"session_id": session}).get_json()["success"]
    times_out(VELOCITY, after=1)                                                            # the first one reads the pace before the check-in
    r = student.post("/focus/checkin", json={"session_id": session, "outcome": "done"})
    body = r.get_json()
    assert r.status_code == 200 and body["task_completed"] and body["velocity"]["before"] and body["velocity"]["after"] is None
    assert sql.one("SELECT status, outcome FROM focus_sessions WHERE id = %s", session) == {"status": "completed", "outcome": "done"}
    for message in ("after focus completion", "Velocity refresh after check-in failed", "after a focus check-in"):
        assert message in caplog.text, message


# --------------------------------------------------------------------------- scheduling
def test_a_rebalance_without_the_memory_reviews(student, sql, times_out):
    student.post("/api/fsrs/units", json={"task_id": student.essay})

    def reviews():
        r = student.post("/api/intelligence/rebalance", json={"time_budget_ms": 250, "iterations": 60})
        body = r.get_json()
        assert r.status_code == 200 and body["options"], body
        return body["reviews"]
    assert reviews() == 1
    times_out("FROM fsrs_states")
    assert reviews() == 0


def test_a_pace_that_cannot_be_saved_is_still_used(student, seed, sql, refuses_writes, caplog):
    for day in range(3):
        ended = NOW - timedelta(days=day, hours=1)
        seed.focus_session(student.user_id, task_id=student.essay, duration_minutes=90, planned_minutes=60, mode="countdown",
                           started_at=utc(ended - timedelta(minutes=90)), completed_at=utc(ended))
    sql("UPDATE planner_tasks SET completed = 1, completed_at = %s WHERE id = %s", utc(NOW), student.essay)
    refuses_writes("user_velocity_profiles")
    r = student.get("/api/telemetry/profile")
    assert r.status_code == 200 and "Could not persist the velocity profile" in caplog.text
    assert sql("SELECT 1 FROM user_velocity_profiles WHERE user_id = %s", student.user_id) == []


def test_calendar_statistics_without_the_deadline_pressure(student, times_out):
    assert student.get("/api/calendar/stats").get_json()["next_72h"]["pressure"]["task_count"] == 1
    times_out(WEEK_EVENTS)
    r = student.get("/api/calendar/stats")
    assert r.status_code == 200 and r.get_json()["next_72h"]["pressure"] is None and r.get_json()["week"]["events"] == 1


# --------------------------------------------------------------------------- nothing left to show: a clean error
@pytest.mark.parametrize("url, query, code", [
    ("/api/analytics/summary", VELOCITY, "ANALYTICS_ERROR"), ("/api/achievements", MASTERY, "ACHIEVEMENTS_ERROR"),
])
def test_a_page_that_is_all_numbers_says_that_it_cannot_load_them(student, monkeypatch, times_out, url, query, code):
    with monkeypatch.context():
        times_out(query)
        r = student.get(url)
        assert (r.status_code, r.get_json()["code"]) == (500, code) and "statement timeout" not in r.get_data(as_text=True)


def test_sample_data_that_cannot_be_cleared_stays_complete(student, sql, times_out):
    sample_seeder.seed_sample_week(student.user_id, "balanced")

    def sample():
        return [sql.scalar(f"SELECT COUNT(*) FROM {table} WHERE user_id = %s AND is_sample", student.user_id)
                for table in ("planner_tasks", "events", "focus_sessions")]
    before = sample()
    times_out("DELETE FROM focus_sessions")
    r = student.post("/api/onboarding/clear-sample")
    assert (r.status_code, r.get_json()["code"]) == (500, "CLEAR_FAILED")
    assert sample() == before and min(before) > 0

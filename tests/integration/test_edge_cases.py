"""Edge cases across the stack (HTTP + PostgreSQL): Unicode and emoji end to end, very long
inputs, sessions that cross local midnight, DST transition days, leap days, and duplicate
submissions of every create/apply action."""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import icalendar
import pytest

import analytics_engine as ae
import crisis_recovery as cr
import db
import mcts_scheduler as m
import scheduling_data
from support.clock import days_ahead
from support.fakes import completion

NY = ZoneInfo("America/New_York")
UNICODE_TITLES = ["Révision 🧪 chimie", "مراجعة الفيزياء", "日本語の宿題", "Ελληνικά ✅", "e\u0301tude combinée", "zero\u200bwidth",
                  "👩🏽‍🔬 lab", "Ünïcødé — “quotes” & <tags>"]


def utc(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


# --------------------------------------------------------------------------- Unicode end to end
@pytest.mark.parametrize("title", UNICODE_TITLES)
def test_unicode_titles_round_trip_through_planner_inspector_and_focus(client, title):
    r = client.post("/planner/add", json={"title": title, "subject": "Chémie 🧪", "estimated_minutes": 30})
    assert r.status_code == 201
    task = r.get_json()["task"]
    assert task["title"] == title.strip()
    assert any(t["title"] == task["title"] for t in client.get("/planner/view").get_json()["tasks"])
    assert client.get(f"/planner/task/{task['id']}/details").get_json()["task"]["title"] == task["title"]
    sid = client.post("/focus/start", json={"task_id": task["id"], "planned_minutes": 25}).get_json()["session_id"]
    assert client.get(f"/focus/cockpit?task_id={task['id']}").get_json()["task"]["title"] == task["title"]
    client.post("/focus/complete", json={"session_id": sid})


def test_unicode_courses_drive_the_analytics_filter(client, seed):
    t = seed.task(client.user_id, "Essai", subject="Français 🇫🇷", estimated_minutes=30)
    seed.focus_session(client.user_id, task_id=t, duration_minutes=40, started_at=utc(datetime.now(timezone.utc) - timedelta(hours=3)),
                       completed_at=utc(datetime.now(timezone.utc) - timedelta(hours=2)))
    s = client.get("/api/analytics/summary").get_json()
    course = next(c for c in s["courses"] if "Fran" in c["name"])
    filtered = client.get("/api/analytics/summary", query_string={"course": course["key"]}).get_json()
    assert filtered["course"] == course["key"] and filtered["kpis"]["focus"]["minutes"] == 40


def test_unicode_calendar_events_survive_the_ics_export(client):
    start, end = (days_ahead(40, hhmm).replace(" ", "T")[:16] for hhmm in ("10:00", "11:00"))
    r = client.post("/api/calendar/events/add", json={"title": "Révision 🧪 — 日本語", "start_time": start, "end_time": end,
                                                      "location": "Salle Ω"})
    assert r.status_code == 201
    cal = icalendar.Calendar.from_ical(client.raw.get("/calendar/export.ics").data)
    assert any(str(v["SUMMARY"]) == "Révision 🧪 — 日本語" and str(v["LOCATION"]) == "Salle Ω" for v in cal.walk("VEVENT"))


def test_unicode_chat_messages_are_stored_and_returned_intact(client, use_ai):
    import ai
    use_ai(completion(parsed=ai.TerraReply(message="D'accord 👍 — 明日", suggested_actions=["Réviser ✅"], proposed_schedule=[],
                                           proposed_tasks=None)))
    body = client.post("/api/ai/chat", json={"query": "Planifie ma semaine 📅 s'il te plaît"}).get_json()
    msgs = client.get(f"/api/ai/threads/{body['thread_id']}/messages").get_json()["messages"]
    assert msgs[0]["content"] == "Planifie ma semaine 📅 s'il te plaît" and msgs[1]["content"] == "D'accord 👍 — 明日"


# --------------------------------------------------------------------------- very long inputs
@pytest.mark.parametrize("path, body", [
    ("/api/ai/chat", {"query": "x" * 20_000}), ("/api/rules/compile", {"text": "y" * 20_000}),
    ("/planner/parse", {"text": "z " * 10_000}), ("/planner/quick-add", {"title": "w" * 10_000}),
    ("/api/calendar/events/add", {"title": "v" * 10_000, "start_time": "2030-01-01T10:00", "end_time": "2030-01-01T11:00"}),
    ("/focus/checkin", {"session_id": 1, "outcome": "done", "reflection": "r" * 50_000}),
])
def test_huge_inputs_are_rejected_or_capped_never_a_crash(client, use_ai, path, body):
    use_ai()
    r = client.post(path, json=body)
    assert r.status_code < 500 or r.get_json()["code"] == "AI_EMPTY"          # the default fake answers empty
    assert len(r.get_data()) < 200_000                    # nothing echoes a megabyte back


def test_a_huge_syllabus_is_truncated_before_it_reaches_the_model(client, use_ai):
    import syllabus_ingest
    fake = use_ai()
    client.post("/api/intelligence/ingest", json={"text": "u" * 400_000})
    sent = fake.calls[0]["messages"][-1]["content"]
    assert len(sent) <= syllabus_ingest.MAX_SOURCE_CHARS + 100


# --------------------------------------------------------------------------- midnight + DST + leap days
def test_a_session_crossing_local_midnight_counts_on_the_day_it_ended(make_client, seed, app):
    c = make_client("America/New_York")
    start = datetime(2027, 3, 9, 23, 50, tzinfo=NY)
    seed.focus_session(c.user_id, duration_minutes=30, started_at=utc(start), completed_at=utc(start + timedelta(minutes=30)))
    with app.app_context():
        s = ae.build_summary(db.get_db(), c.user_id, "7d", None, now=datetime(2027, 3, 10, 18, 0, tzinfo=NY))
    cells = {x["date"]: x for x in s["heatmap"]["cells"]}
    assert cells["2027-03-10"]["minutes"] == 30 and cells["2027-03-09"]["minutes"] == 0
    assert s["kpis"]["focus"]["minutes"] == 30 and s["kpis"]["streak"]["current"] == 1


def test_the_spring_forward_week_plans_no_block_in_the_missing_hour(make_client, seed, sql, app):
    c = make_client("America/New_York")
    assert c.post("/api/intelligence/preferences", json={"work_start": "00:00", "work_end": "06:00",
                                                         "max_daily_minutes": 360}).status_code == 200
    seed.task(c.user_id, "Night owl essay", estimated_minutes=300, due_date="2027-03-15", due_time="02:30")
    now = datetime(2027, 3, 14, 0, 5, tzinfo=NY)
    with app.app_context():
        tasks, events, existing, cfg, _meta = scheduling_data.load_inputs(db.get_db(), c.user_id, now=now,
                                                                          overrides={"horizon_days": 2})
    result = m.optimize(tasks, events, cfg, existing_blocks=existing)
    spans = sorted((datetime.fromisoformat(b["start"]), datetime.fromisoformat(b["end"])) for b in result.options[0]["blocks"])
    assert spans and all(e > s for s, e in spans)
    assert all(b >= a_end for (_a, a_end), (b, _e) in zip(spans, spans[1:]))            # no double booking at 03:00
    assert not any(s.astimezone(NY).hour == 2 for s, _e in spans if s.astimezone(NY).date().isoformat() == "2027-03-14")
    f = cr.forecast(tasks, events, cfg, sustainable_minutes=180)                         # a 02:30 deadline that doesn't exist
    assert all(0 <= d["probability"] <= 1 for d in f["deadlines"])


@pytest.mark.parametrize("day, local_start, local_end, real_hours", [
    (datetime(2027, 3, 14), (1, 0), (4, 0), 2.0),        # spring forward: 1 AM -> 4 AM is only 2 real hours
    (datetime(2027, 11, 7), (0, 30), (2, 30), 3.0),      # fall back: 0:30 -> 2:30 is 3 real hours
])
def test_calendar_stats_count_real_hours_across_dst(make_client, seed, app, day, local_start, local_end, real_hours):
    import calendar_stats
    c = make_client("America/New_York")
    start = day.replace(hour=local_start[0], minute=local_start[1], tzinfo=NY)
    end = day.replace(hour=local_end[0], minute=local_end[1], tzinfo=NY)
    seed.event(c.user_id, "Overnight lab", utc(start), utc(end))
    with app.app_context():
        st = calendar_stats.compute(db.get_db(), c.user_id, now=day.replace(hour=12, tzinfo=NY))
    assert st["week"]["scheduled_hours"] == real_hours and st["week"]["events"] == 1


@pytest.mark.parametrize("old_name", ["Asia/Calcutta", "America/Indianapolis", "Europe/Kiev"])
def test_calendar_stats_for_a_browser_that_uses_an_old_zone_name(make_client, seed, old_name):
    """Browsers still report these names; PostgreSQL on current Debian and Ubuntu versions doesn't know them."""
    c = make_client(old_name)
    today = datetime.now(ZoneInfo(old_name)).replace(second=0, microsecond=0)
    for hour in (0, 22):                                                                  # on two different days in UTC
        start = today.replace(hour=hour, minute=30)
        seed.event(c.user_id, "Lab", utc(start), utc(start + timedelta(hours=1)))
    r = c.get("/api/calendar/stats")
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["busiest_day"] == {"date": today.date().isoformat(), "weekday": today.strftime("%A"), "hours": 2.0}


def test_a_leap_day_is_a_normal_day_in_analytics_and_export(make_client, seed, app):
    c = make_client("UTC")
    seed.focus_session(c.user_id, duration_minutes=45, started_at="2028-02-29 10:00:00", completed_at="2028-02-29 10:45:00")
    now = datetime(2028, 3, 10, 12, 0, tzinfo=timezone.utc)
    with app.app_context():
        s = ae.build_summary(db.get_db(), c.user_id, "30d", None, now=now)
        ctx = ae.prepare(db.get_db(), c.user_id, "30d", None, now=now)
    cells = {x["date"]: x for x in s["heatmap"]["cells"]}
    assert cells["2028-02-29"]["minutes"] == 45 and s["kpis"]["focus"]["minutes"] == 45
    rows = ae.export_rows(ctx["sessions"], ctx["tasks"], ctx["rng"])
    assert len(rows) == 30 and {"date": "2028-02-29", "focus_minutes": 45, "sessions": 1, "tasks_completed": 0} in rows


def test_the_edges_of_the_calendar_are_refused_and_an_old_row_there_does_not_break_the_page(make_client, seed):
    """9999-12-31 in New York is already the year 10000 in UTC, which no date can hold."""
    c = make_client("America/New_York")
    for start, end in (("9999-12-31T22:00", "9999-12-31T23:00"), ("0001-01-01T00:00", "0001-01-01T01:00")):
        r = c.post("/api/calendar/events/add", json={"title": "Far away", "start_time": start, "end_time": end})
        assert r.status_code == 400 and "year" in r.get_json()["error"]
    seed.task(c.user_id, "Saved before the check existed", due_date="9999-12-31", due_time="23:59")
    seed.task(c.user_id, "Essay", due_date="2030-01-10", due_time="17:00")
    feed = c.get("/api/calendar/feed?start=2030-01-01T00:00:00Z&end=2030-02-01T00:00:00Z").get_json()["feed"]
    assert [item["title"] for item in feed] == ["Essay"]


def test_event_details_are_stored_up_to_a_limit(client, sql):
    r = client.post("/api/calendar/events/add", json={"title": "Lab", "start_time": "2030-01-05T10:00", "end_time": "2030-01-05T11:00",
                                                      "description": "d" * 9000, "location": "l" * 900, "category": "c" * 900})
    row = sql.one("SELECT description, location, category FROM events WHERE id = %s", r.get_json()["event_id"])
    assert [len(row[k]) for k in ("description", "location", "category")] == [5000, 255, 100]


def test_a_recurring_task_steps_over_feb_29(client, sql):
    r = client.post("/planner/quick-add", json={"title": "Daily flashcards", "recurrence": "daily", "due_date": "2028-02-28"})
    task = r.get_json()["task"]
    client.post(f"/planner/toggle/{task['id']}")
    spawned = sql("SELECT due_date FROM planner_tasks WHERE user_id = %s AND title = 'Daily flashcards' ORDER BY id", client.user_id)
    assert [x["due_date"] for x in spawned][1] > "2028-02-28"


# --------------------------------------------------------------------------- duplicate submissions
def test_starting_focus_twice_keeps_one_active_session(client, sql):
    first = client.post("/focus/start", json={"planned_minutes": 25})
    second = client.post("/focus/start", json={"planned_minutes": 25})
    assert first.status_code == 200 and second.status_code in (200, 409)
    assert sql.scalar("SELECT COUNT(*) FROM focus_sessions WHERE user_id = %s AND status = 'active'", client.user_id) == 1


def test_completing_twice_is_idempotent_and_abandon_after_complete_changes_nothing(client, sql):
    sid = client.post("/focus/start", json={"planned_minutes": 25}).get_json()["session_id"]
    first = client.post("/focus/complete", json={"session_id": sid}).get_json()
    again = client.post("/focus/complete", json={"session_id": sid}).get_json()
    assert again["already"] == "completed" and again["minutes"] == first["minutes"]       # no double credit
    client.post("/focus/abandon", json={"session_id": sid})
    row = sql.one("SELECT status, duration_minutes FROM focus_sessions WHERE id = %s", sid)
    assert row == {"status": "completed", "duration_minutes": first["minutes"]}


def test_double_clicking_apply_or_accept_never_writes_twice(client, sql):
    client.post("/planner/add", json={"title": "Essay", "estimated_minutes": 60,
                                      "due_date": (datetime.now(timezone.utc) + timedelta(days=3)).date().isoformat()})
    plan = client.post("/api/intelligence/rebalance", json={"time_budget_ms": 250}).get_json()
    codes = [client.post("/api/intelligence/rebalance/apply", json={"proposal_id": plan["proposal_id"]}).status_code for _ in range(3)]
    assert codes == [200, 409, 409]
    assert sql.scalar("SELECT COUNT(*) FROM ai_revisions WHERE user_id = %s AND kind = 'rebalance'", client.user_id) == 1


def test_acknowledging_badges_twice_is_idempotent(client, seed):
    seed.focus_session(client.user_id, duration_minutes=70, started_at=utc(datetime.now(timezone.utc) - timedelta(hours=3)),
                       completed_at=utc(datetime.now(timezone.utc) - timedelta(hours=2)))
    new = [b["id"] for b in client.get("/api/achievements").get_json()["new"]]
    assert new and client.post("/api/achievements/seen", json={"ids": new}).get_json()["marked"] == len(new)
    assert client.post("/api/achievements/seen", json={"ids": new}).get_json()["marked"] == 0


def test_enabling_the_feed_twice_keeps_the_same_link(client, monkeypatch):
    monkeypatch.setenv("APP_BASE_URL", "https://sp.example.com")
    first = client.post("/api/calendar/subscription/enable").get_json()["url"]
    assert client.post("/api/calendar/subscription/enable").get_json()["url"] == first

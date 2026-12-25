"""The dashboard with real PostgreSQL data: the full-viewport workspace, every widget, escaping
of user content, overlapping events split into lanes, the 72h pressure / focus velocity model,
CRUD that still goes through the classic planner routes, theme persistence + legacy 'nordic'
migration, and the unverified-email banner. One student's seeded week (TestDashboard, in order)."""
import json
import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from flask import render_template_string, session

import dashboard_data
import db
import settings_store
from support.clock import days_ahead, noon_zone

TZ = ZoneInfo("America/New_York")


@pytest.fixture(scope="module")
def dash(app, sql):
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("OPENAI_API_KEY", "x")
        sql("DELETE FROM auth_throttle")
        c = app.test_client()
        c.get("/signup")

        def tok():
            with c.session_transaction() as s:
                return s["csrf_token"]
        email = f"dash-{datetime.now().timestamp():.0f}@ws.test"
        c.post("/signup", data={"email": email, "password": "Str0ng-Passw0rd!", "timezone": "America/New_York"},
               headers={"X-CSRF-Token": tok(), "X-Requested-With": "XMLHttpRequest"})
        uid = sql.scalar("SELECT id FROM users WHERE email = %s", email)
        now = datetime.now(TZ)
        today = now.date()

        def d(n):
            return (today + timedelta(days=n)).isoformat()
        ids = {}
        for key, body in {
            "over": dict(title="Overdue essay", due_date=d(-1), due_time="17:00", estimated_minutes=90, priority=1, subject="English"),
            "today": dict(title="Chem lab report", due_date=d(0), due_time="23:30", estimated_minutes=120, priority=1, subject="Chem"),
            "t2": dict(title="Calc FRQ set", due_date=d(1), due_time="09:00", estimated_minutes=60, priority=2),
            "t5": dict(title="APUSH DBQ", due_date=d(5), due_time="18:00", estimated_minutes=75, priority=3),
            "none": dict(title="Read novel ch. 4", estimated_minutes=45, priority=2),
            "xss": dict(title="<script>alert(1)</script> task", due_date=d(0), due_time="22:00", estimated_minutes=10),
        }.items():
            r = c.post("/planner/add", json=body, headers={"X-CSRF-Token": tok()})
            assert r.status_code == 201, (key, r.get_data(as_text=True)[:100])
            ids[key] = r.get_json()["task"]["id"]

        def utc(dt):
            return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        base = datetime.combine(today, datetime.min.time(), tzinfo=TZ)
        for title, start, end, all_day in (
                ("Practice", utc(base.replace(hour=15)), utc(base.replace(hour=17)), 0),
                ("Overlap sync", utc(base.replace(hour=15, minute=30)), utc(base.replace(hour=16, minute=15)), 0),
                ("Early class", utc(base.replace(hour=6)), utc(base.replace(hour=7)), 0),     # outside 8-22: range widens
                ("Tomorrow lab", utc((base + timedelta(days=1)).replace(hour=13)), utc((base + timedelta(days=1)).replace(hour=14)), 0),
                ("School holiday", d(2), d(3), 1)):
            sql.insert("events", user_id=uid, username="dash", title=title, start_time=start, end_time=end, is_all_day=all_day)
        for i in range(7):
            when = (base - timedelta(days=i)).replace(hour=12).astimezone(timezone.utc).replace(tzinfo=None)
            sql.insert("focus_sessions", user_id=uid, status="completed", duration_minutes=25 * (i % 3 + 1), completed_at=when,
                       started_at=when, mode="pomodoro")
        yield SimpleNamespace(c=c, tok=tok, uid=uid, ids=ids, now=now, html=c.get("/dashboard").get_data(as_text=True))


class TestDashboard:
    def test_the_workspace_renders_every_region_and_widget(self, dash):
        html = dash.html
        assert 'class="ws min-h-screen w-full"' in html
        assert all(x in html for x in ('id="rail"', 'id="main"', 'id="inspector"'))
        assert re.search(r'<html lang="en" data-theme="obsidian"', html)
        assert "nordic" not in html.lower()
        assert re.findall(r'data-theme-choice="(\w+)"', html) == ["obsidian", "modern", "glass", "midnight"]
        assert 'id="dictMic"' in html and 'data-slot="transcript"' in html
        assert 'data-action="rebalance-week"' in html and "Rebalance Week" in html
        assert all(x in html for x in ("Deadline pressure · 72h", 'data-slot="focus-velocity"', 'data-slot="pacing"', "Next up"))
        assert re.findall(r'data-level="(\w+)"', html) == ["low", "okay", "high"] and "wearable" not in html.lower()
        assert html.count('<div class="metric">') == 5 and "New task" not in html          # tasks go into the bar below
        assert html.count('role="tab"') == 7 and html.count('role="tabpanel"') == 7
        assert len(re.findall(r'role="tabpanel"[^>]*data-day-panel="[^"]+" hidden', html)) == 6

    def test_user_content_is_escaped_and_the_canvas_shows_the_week(self, dash):
        html = dash.html
        assert "<script>alert(1)</script>" not in html and "&lt;script&gt;alert(1)&lt;/script&gt;" in html
        assert re.search(r'Pending<span class="wide-only"> tasks</span></span></span>\s*<span class="metric-value">6<', html)
        assert "Overdue essay" in html and "Was due yesterday" in html and "Read novel ch. 4" in html
        assert "Overdue ·" not in html and "is-danger" not in html                        # late, and no reason to shout
        assert "6 AM" in html and "Early class" in html                                   # timeline widened
        assert html.count("width: calc(50.0% - 4px)") >= 2                                # overlapping lanes
        assert "School holiday" in html
        assert f'action="/planner/toggle/{dash.ids["today"]}"' in html

    def test_the_bar_knows_what_the_planners_bar_knows(self, dash):
        """The same text means the same in both, so the page has to say the same about the student."""
        def knows():
            return json.loads(re.search(r'id="barKnows">(.*?)</script>', dash.c.get("/dashboard").get_data(as_text=True))[1])
        assert knows()["semester_start"] is None
        dash.c.post("/api/intelligence/preferences", json={"semester_start_date": "2027-01-11"}, headers={"X-CSRF-Token": dash.tok()})
        bar, planner = knows(), dash.c.get("/planner/view").get_json()
        assert sorted(bar) == ["courses", "now_minutes", "semester_start", "tasks", "today"]
        assert bar["semester_start"] == planner["semester_start"] == "2027-01-11" and bar["courses"] == planner["courses"] != []
        assert {(t["id"], t["title"]) for t in bar["tasks"]} == {(t["id"], t["title"]) for t in planner["all_tasks"] if not t["completed"]}
        assert "<script>alert(1)</script> task" in {t["title"] for t in bar["tasks"]}      # ...which didn't end the script it is in
        then, now = (datetime.fromisoformat(x["today"]) + timedelta(minutes=x["now_minutes"]) for x in (bar, planner))
        assert timedelta() <= now - then <= timedelta(minutes=1)

    def test_the_workspace_data_model(self, dash, app):
        with app.test_request_context("/"):
            conn = db.get_db()
            st = settings_store.get_settings(conn, dash.uid)
            rows = [dict(t) for t in conn.execute("SELECT * FROM planner_tasks WHERE user_id=%s AND is_deleted=0 AND completed=0",
                                                  (dash.uid,)).fetchall()]
            out = dashboard_data.build(conn, dash.uid, TZ, dash.now, st, rows)
        pr = out["pressure"]
        assert pr["task_count"] == 4 and pr["overdue_count"] == 1
        assert pr["pct"] > 0 and pr["level"] in ("light", "steady", "tight", "over")
        assert len(out["velocity"]["bars"]) == 7 and out["velocity"]["has_data"] and out["velocity"]["bars"][-1]["is_today"]
        assert out["week"][0]["is_today"] and len(out["week"][0]["overdue"]) == 1
        assert [e["title"] for e in out["week"][1]["events"]] == ["Tomorrow lab"]

    def test_crud_still_works_through_the_classic_routes(self, dash, sql):
        c, tok, ids = dash.c, dash.tok, dash.ids
        r = c.post(f"/planner/toggle/{ids['today']}", headers={"X-CSRF-Token": tok(), "Referer": "http://localhost/dashboard"})
        assert r.status_code == 302 and r.headers["Location"].endswith("/dashboard")
        assert sql.scalar("SELECT completed FROM planner_tasks WHERE id = %s", ids["today"]) == 1
        r = c.post("/planner/quick-add", json={"title": "Quick add via bar", "priority": 1}, headers={"X-CSRF-Token": tok()})
        assert r.status_code == 201 and r.get_json()["task"]["priority"] == 1
        r = c.post("/focus/start", json={"task_id": ids["t2"], "mode": "pomodoro", "duration_minutes": 25},
                   headers={"X-CSRF-Token": tok()})
        assert r.status_code in (200, 201) and c.get("/focus/active").status_code == 200
        r = c.post(f"/planner/delete/{ids['xss']}", headers={"X-CSRF-Token": tok(), "X-Requested-With": "XMLHttpRequest"})
        assert r.status_code == 200

    @pytest.mark.parametrize("path", ["/planner", "/calendar", "/study", "/ai", "/analytics", "/settings"])
    def test_every_page_still_renders_with_the_theme_boot(self, dash, path):
        rr = dash.c.get(path)
        assert rr.status_code == 200
        if path != "/settings":
            assert b"theme-boot.js" in rr.data and b"nordic" not in rr.data.lower()

    def test_themes_persist_and_legacy_nordic_is_migrated(self, dash, sql):
        c, tok = dash.c, dash.tok
        r = c.post("/api/settings", json={"changes": {"theme": "glass"}}, headers={"X-CSRF-Token": tok()})
        assert r.status_code == 200 and r.get_json()["settings"]["theme"] == "glass"
        assert '<html lang="en" data-theme="glass"' in c.get("/dashboard").get_data(as_text=True)
        assert c.post("/api/settings", json={"changes": {"theme": "nordic"}}, headers={"X-CSRF-Token": tok()}).status_code == 400
        sql("""UPDATE users SET preferences = jsonb_set(preferences, '{theme}', '"nordic"') WHERE id = %s""", dash.uid)
        assert '<html lang="en" data-theme="obsidian"' in c.get("/dashboard").get_data(as_text=True)
        tiles = re.findall(r'data-value="(\w+)" class="theme-tile"', c.get("/settings").get_data(as_text=True))
        assert tiles == ["obsidian", "modern", "glass", "midnight"]

    def test_the_unverified_banner_shows_until_verified(self, dash, sql):
        html = dash.c.get("/dashboard").get_data(as_text=True)
        assert 'id="spvb"' in html and "Resend verification email" in html
        assert 'id="spvb-x"' in html and 'data-endpoint="/resend-verification"' in html
        sql("UPDATE users SET email_verified = TRUE WHERE id = %s", dash.uid)
        assert 'id="spvb"' not in dash.c.get("/dashboard").get_data(as_text=True)


# --------------------------------------------------------------------------- the model at a fixed moment
MONDAY = datetime(2027, 1, 4, 8, 0, tzinfo=TZ)


@pytest.fixture
def workspace(app, make_client, sql):
    """``workspace(minutes_due=..., events=[...])`` -> the dashboard's data on Monday 8 AM (working hours 8 AM to 10 PM)."""
    def build(minutes_due=0, events=()):
        c = make_client("America/New_York")
        if minutes_due:
            sql.insert("planner_tasks", user_id=c.user_id, title="Paper", due_date="2027-01-06", due_time="17:00", estimated_minutes=minutes_due)
        for title, start, end, all_day in events:
            sql.insert("events", user_id=c.user_id, title=title, start_time=start, end_time=end, is_all_day=all_day)
        with app.test_request_context("/"):
            conn = db.get_db()
            rows = [dict(r) for r in conn.execute("SELECT * FROM planner_tasks WHERE user_id = %s", (c.user_id,)).fetchall()]
            return dashboard_data.build(conn, c.user_id, TZ, MONDAY, settings_store.get_settings(conn, c.user_id), rows)
    return build


@pytest.mark.parametrize("minutes, level", [(0, "light"), (875, "light"), (885, "steady"), (1760, "steady"), (1770, "tight"), (2515, "tight"), (2525, "over")])
def test_deadline_pressure_is_the_work_due_against_the_time_left(workspace, minutes, level):
    pressure = workspace(minutes)["pressure"]                                             # 3 days of 14 hours: 2,520 minutes
    assert (pressure["level"], pressure["pct"]) == (level, round(minutes / 25.2)) and pressure["bar_pct"] <= 100


def test_no_time_left_is_full_pressure_only_if_something_is_due(workspace):
    trip = [("Trip", "2027-01-04 13:00:00", "2027-01-05 03:00:00", 0), ("Trip", "2027-01-05 13:00:00", "2027-01-06 03:00:00", 0),
            ("Trip", "2027-01-06 13:00:00", "2027-01-07 03:00:00", 0)]                     # 8 AM to 10 PM on all three days
    assert workspace(30, trip)["pressure"]["level"] == "over" and workspace(0, trip)["pressure"]["level"] == "light"


def test_events_with_odd_times_do_not_break_the_week(workspace):
    """An end before its start is drawn as half an hour, one after midnight up to midnight. What can't be read is left out."""
    monday, tuesday, wednesday = workspace(events=[
        ("Ends before it starts", "2027-01-04 15:00:00", "2027-01-04 14:00:00", 0), ("No end", "2027-01-04 17:00:00", "", 0),
        ("Party", "2027-01-05 03:00:00", "2027-01-05 07:00:00", 0), ("Unreadable", "2027-01-04 soon", "2027-01-04 17:00:00", 0),
        ("Unreadable day", "2027-01-0x", "2027-01-05", 1), ("Holiday", "2027-01-04", "2027-01-05", 1), ("No end", "2027-01-05", "2027-01-05", 1),
    ])["week"][:3]
    assert {e["title"]: e["when"] for e in monday["events"]} == {
        "Ends before it starts": "10:00 AM – 10:30 AM", "No end": "12:00 PM – 12:30 PM", "Party": "10:00 PM – 2:00 AM"}
    assert [[(e["title"], e["note"]) for e in day["all_day"]] for day in (monday, tuesday, wednesday)] == [
        [("Holiday", None)], [("No end", None), ("Party", "until 2:00 AM")], []]


def test_an_event_over_several_days_is_on_every_one_of_them(workspace):
    """Regression: a trip from Monday to Wednesday was on Monday alone. On Tuesday the dashboard said "Nothing on the calendar" and
    counted the whole day as free."""
    trip = workspace(60, [("Ski trip", "2027-01-04 22:00:00", "2027-01-07 01:00:00", 0)])                # Monday 5 PM to Wednesday 8 PM
    monday, tuesday, wednesday, thursday = trip["week"][:4]
    assert [e["when"] for e in monday["events"]] == ["5:00 PM – Wed 8:00 PM"] and monday["events"][0]["end_min"] == 24 * 60
    assert (tuesday["events"], [e["title"] for e in tuesday["all_day"]]) == ([], ["Ski trip"])
    assert [(e["when"], e["top"]) for e in wednesday["events"]] == [("until 8:00 PM", 0)] and thursday["event_count"] == 0
    assert [day["event_count"] for day in (monday, tuesday, wednesday)] == [1, 1, 1]
    assert [day["load_pct"] for day in (tuesday, wednesday)] == [0, 50]                       # an hour of work, two hours are left on Wednesday
    assert trip["pressure"]["capacity_hours"] == 9 + 0 + 2                                    # Monday until 5 PM, and Wednesday evening


def test_a_night_is_drawn_where_it_ends(workspace):
    saturday, sunday = workspace(events=[("Night shift", "2027-01-05 03:00:00", "2027-01-05 15:00:00", 0)])["week"][:2]           # 10 PM to 10 AM
    assert [(e["when"], e["height"]) for e in saturday["events"]] == [("10:00 PM – 10:00 AM", 118)]
    assert [(e["when"], e["top"], e["height"]) for e in sunday["events"]] == [("until 10:00 AM", 0, 118)]          # from 8 AM, where the day begins
    assert sunday["timeline"]["hours"][0]["label"] == "8 AM"


def test_only_the_day_with_an_early_event_begins_early(workspace):
    """Regression: one event at 12:30 AM on any of the seven days made every day begin at midnight, with eight empty hours."""
    monday, tuesday, wednesday = workspace(events=[("Early swim", "2027-01-05 05:30:00", "2027-01-05 06:30:00", 0),
                                                   ("Concert", "2027-01-07 02:00:00", "2027-01-07 04:30:00", 0)])["week"][:3]
    assert [day["timeline"]["hours"][0]["label"] for day in (monday, tuesday, wednesday)] == ["8 AM", "12 AM", "8 AM"]
    assert [day["timeline"]["hours"][-1]["label"] for day in (monday, tuesday, wednesday)] == ["9 PM", "9 PM", "11 PM"]
    assert monday["timeline"]["now_px"] == 0 and tuesday["timeline"]["now_px"] is None


def test_very_short_events_do_not_lie_on_top_of_each_other(workspace):
    """Regression: each is drawn 26 pixels high, however short it is, so five of ten minutes covered each other."""
    calls = [(f"Call {n}", f"2027-01-04 15:{n}0:00", f"2027-01-04 15:{n}9:00", 0) for n in range(5)]
    events = workspace(events=calls)["week"][0]["events"]
    boxes = [(e["left_pct"], e["left_pct"] + e["width_pct"], e["top"], e["top"] + e["height"]) for e in events]
    for n, (left, right, top, bottom) in enumerate(boxes):
        for other_left, other_right, other_top, other_bottom in boxes[n + 1:]:
            assert right <= other_left + .1 or other_right <= left + .1 or bottom <= other_top or other_bottom <= top


def test_time_that_two_events_share_is_taken_once_and_free_ones_take_none(workspace, sql):
    events = [("Lab", "2027-01-04 15:00:00", "2027-01-04 17:00:00", 0), ("Lab talk", "2027-01-04 16:00:00", "2027-01-04 18:00:00", 0),
              ("Before work", "2027-01-04 11:00:00", "2027-01-04 12:00:00", 0), ("Due", "2027-01-04 20:00:00", "2027-01-04 20:00:00", 0)]
    assert workspace(30, events)["pressure"]["capacity_hours"] == 42 - 3
    event = {"start_min": 600, "end_min": 660, "busy": False}
    assert dashboard_data.busy_minutes([event], 0, 1440) == 0 and dashboard_data.busy_minutes([{**event, "busy": True}], 0, 1440) == 60


def test_seventy_two_hours_end_on_the_fourth_day(app, make_client):
    """Regression: from noon on, the hours of the fourth morning were missing, although what is due then counted."""
    c = make_client("America/New_York")
    with app.test_request_context("/"):
        conn = db.get_db()
        settings = settings_store.get_settings(conn, c.user_id)
        free = [dashboard_data.build(conn, c.user_id, TZ, MONDAY.replace(hour=hour), settings, [])["pressure"]["capacity_hours"] for hour in (8, 12, 22)]
    assert free == [42, 42, 42]


def test_a_calendar_that_is_switched_off_is_off_here_too(make_client, seed, sql):
    """Regression: the calendar page left it out, the dashboard went on counting it."""
    c = make_client("America/New_York")
    school = sql.insert("calendar_connections", user_id=c.user_id, provider="ics", external_calendar_id="k", display_name="School")
    noon = datetime.now(TZ).replace(hour=12, minute=0)
    seed.event(c.user_id, "Chemistry", noon.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
               (noon + timedelta(hours=1)).astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"), connection_id=school, provider="ics", source="ics")

    def shown():
        page = c.raw.get("/dashboard").get_data(as_text=True)
        return "Chemistry" in page, c.get("/api/calendar/stats").get_json()["next_72h"]["pressure"]["capacity_hours"]
    before = shown()
    sql("UPDATE calendar_connections SET is_visible = FALSE WHERE id = %s", school)
    after = shown()
    assert before[0] and not after[0] and after[1] >= before[1]


def test_hiding_events_changes_what_is_shown_but_not_the_numbers(make_client, seed):
    """Regression: with "Dashboard: schedule" off, what is on the calendar counted as free time."""
    c = make_client("America/New_York")
    tomorrow = (datetime.now(TZ) + timedelta(days=1)).replace(hour=9, minute=0)
    seed.event(c.user_id, "Field trip", *(moment.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S") for moment in (tomorrow, tomorrow + timedelta(hours=8))))

    def page():
        text = " ".join(c.raw.get("/dashboard").get_data(as_text=True).split())
        return "Field trip" in text, re.search(r"[\d.]+ h of work vs [\d.]+ h free", text)[0]
    shown, numbers = page()
    c.post("/api/settings", json={"changes": {"dashboard_show_events": False}})
    assert shown and page() == (False, numbers)


def test_the_suggestion_for_a_day_with_events_but_no_tasks(make_client, seed):
    c = make_client(noon_zone())
    assert "Your plan is clear right now" in c.raw.get("/dashboard").get_data(as_text=True)
    seed.event(c.user_id, "Practice", days_ahead(0, datetime.now(timezone.utc).strftime("%H:%M")), days_ahead(0, "23:59"), source="calendar")
    assert "Your task list is light today" in c.raw.get("/dashboard").get_data(as_text=True)


def test_times_follow_the_students_clock_everywhere(client, app):
    def shown(*values):
        with app.test_request_context("/"):
            session["user_id"], session["sv"] = client.user_id, 0
            return [render_template_string("{{ value | clock }}", value=v) for v in values]
    odd = datetime(2027, 1, 4, 9, 5)
    assert shown("17:30", "09:05:00", odd, "soon", "", None) == ["5:30 PM", "9:05 AM", "9:05 AM", "soon", "", ""]
    client.post("/api/settings", json={"changes": {"time_format": "24h"}})
    assert shown("17:30", odd, "soon") == ["17:30", "09:05", "soon"]

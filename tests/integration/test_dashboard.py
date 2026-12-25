"""The dashboard with real PostgreSQL data: the full-viewport workspace, every widget, escaping
of user content, overlapping events split into lanes, the 72h pressure / focus velocity model,
CRUD that still goes through the classic planner routes, theme persistence + legacy 'nordic'
migration, and the unverified-email banner. One student's seeded week (TestDashboard, in order)."""
import json
import re
from datetime import datetime, timedelta, timezone
from html import unescape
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


def text(html):
    """What a reader sees of a piece of HTML."""
    return " ".join(unescape(re.sub(r"<[^>]+>", " ", html)).split())


def knows(page):
    """What the page tells the parser of its add bar."""
    return json.loads(re.search(r'<script type="application/json" id="parseContext">(.*?)</script>', page, re.S).group(1))


def figures(page):
    return [text(li) for li in re.findall(r'<li class="metric">(.*?)</li>', page, re.S)]


class TestDashboard:
    def test_the_workspace_renders_every_region_and_widget(self, dash):
        html = dash.html
        assert 'class="ws min-h-screen w-full"' in html
        assert all(x in html for x in ('id="rail"', 'id="main"', 'id="inspector"'))
        assert re.search(r'<html lang="en" data-theme="obsidian"', html)
        assert "nordic" not in html.lower()
        assert re.findall(r'data-theme-choice="(\w+)"', html) == ["obsidian", "modern", "glass", "midnight"]
        assert html.index('id="addBar"') < html.index('id="startWith"') < html.index('id="figures"') < html.index('id="schedule"')
        assert "The next 3 days" in html and 'data-inspector="closed"' in html
        assert html.count('role="tab"') == 7 and html.count('role="tabpanel"') == 7
        assert len(re.findall(r'role="tabpanel"[^>]*data-day-panel="[^"]+" hidden', html)) == 6

    def test_user_content_is_escaped_and_the_canvas_shows_the_week(self, dash):
        html = dash.html
        assert "<script>alert(1)</script>" not in html and "&lt;script&gt;alert(1)&lt;/script&gt;" in html
        assert figures(html) == ["6 open tasks · 7 h", "25 /120 min focus today", "7 day streak", "3 events today", "0 % done"]
        assert "Overdue essay" in html and "Was due yesterday" in html and "Read novel ch. 4" in html
        assert "Overdue ·" not in html and "is-danger" not in html                        # late, and no reason to shout
        assert "6 AM" in html and "Early class" in html                                   # timeline widened
        assert html.count("width: calc(50.0% - 4px)") >= 2                                # overlapping lanes
        assert "School holiday" in html
        assert f'action="/planner/toggle/{dash.ids["today"]}"' in html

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
        assert out["velocity"]["minutes"] == [25, 50, 75, 25, 50, 75, 25] and out["velocity"]["today"] == 25 and out["velocity"]["has_data"]
        assert out["week"][0]["is_today"] and len(out["week"][0]["overdue"]) == 1
        assert [e["title"] for e in out["week"][1]["events"]] == ["Tomorrow lab"]

    def test_crud_still_works_through_the_classic_routes(self, dash, sql):
        c, tok, ids = dash.c, dash.tok, dash.ids
        r = c.post(f"/planner/toggle/{ids['today']}", headers={"X-CSRF-Token": tok(), "Referer": "http://localhost/dashboard"})
        assert r.status_code == 302 and r.headers["Location"].endswith("/dashboard")
        assert sql.scalar("SELECT completed FROM planner_tasks WHERE id = %s", ids["today"]) == 1
        r = c.post("/planner/add", json={"title": "Quick add via bar p1 tomorrow"}, headers={"X-CSRF-Token": tok()})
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
    assert {e["title"]: (e["start_label"], e["end_label"]) for e in monday["events"]} == {
        "Ends before it starts": ("10:00 AM", "10:30 AM"), "No end": ("12:00 PM", "12:30 PM"), "Party": ("10:00 PM", "12:00 AM")}
    assert [[e["title"] for e in day["all_day"]] for day in (monday, tuesday, wednesday)] == [["Holiday"], ["No end"], []]


# --------------------------------------------------------------------------- the one task to start with
WEDNESDAY = datetime(2027, 1, 6, 15, 0, tzinfo=TZ)


@pytest.fixture
def first(app, make_client, sql):
    """``first({title: (due date, due time, priority)}, blocks={title: start}, needs={title: title})`` -> what the dashboard
    says to start with on Wednesday, January 6, at 3 PM."""
    def pick(tasks, blocks=None, needs=None, use_24h=False):
        c = make_client("America/New_York")
        ids = {}
        for title, (date, time, priority, *more) in tasks.items():
            ids[title] = sql.insert("planner_tasks", user_id=c.user_id, title=title, due_date=date, due_time=time, priority=priority,
                                    **(more[0] if more else {}))
        for step, (of, done) in (needs or {}).pop("steps", {}).items():
            ids[step] = sql.insert("planner_tasks", user_id=c.user_id, title=step, parent_id=ids[of], completed=done)
        for title, start in (blocks or {}).items():
            start = datetime.fromisoformat(f"2027-01-{start}").replace(tzinfo=TZ).astimezone(timezone.utc)
            sql.insert("events", user_id=c.user_id, title="Study", start_time=f"{start:%Y-%m-%d %H:%M:%S}", is_all_day=0, source="ai",
                       end_time=f"{start + timedelta(hours=1):%Y-%m-%d %H:%M:%S}", planner_task_id=ids[title])
        for title, before in (needs or {}).items():
            sql.insert("task_dependencies", returning="task_id", user_id=c.user_id, task_id=ids[title], depends_on_task_id=ids[before])
        with app.test_request_context("/"):
            conn = db.get_db()
            settings = {**settings_store.get_settings(conn, c.user_id), "time_format": "24h" if use_24h else "12h"}
            found = dashboard_data.start_with(conn, c.user_id, WEDNESDAY, settings, dashboard_data.fetch_active_tasks(conn, c.user_id))
        return found and (found["title"], *(fact for fact in found["facts"] if fact != "30 min"))           # (every task has that)
    return pick


NO_DATE = None, None
TODAY, TOMORROW, YESTERDAY, LAST_WEEK = "2027-01-06", "2027-01-07", "2027-01-05", "2026-12-30"


@pytest.mark.parametrize("tasks, blocks, answer", [
    ({}, {}, None),
    ({"Lab": (TODAY, "16:00", 1), "Essay": ("2027-01-10", "09:00", 3)}, {"Essay": "06 14:30"},            # the plan says: now
     ("Essay", "Planned for now", "due Sunday, 9:00 AM")),
    ({"Poem": (TODAY, "23:00", 1), "Lab": (TODAY, "17:00", 3)}, {}, ("Lab", "Due today, 5:00 PM")),        # the next deadline
    ({"Poem": (TODAY, None, 3), "Lab": (TODAY, "23:59", 1)}, {}, ("Lab", "Due today")),                    # ...or what matters more
    ({"Late": (YESTERDAY, None, 1), "Lab": (TODAY, "21:00", 3)}, {}, ("Lab", "Due today, 9:00 PM")),       # this one can still be on time
    ({"Late": (YESTERDAY, None, 3), "Essay": (TOMORROW, None, 1)}, {"Essay": "06 18:00"}, ("Late", "Was due yesterday")),
    ({"Late": (YESTERDAY, None, 2), "Missed": (TODAY, "09:00", 1)}, {}, ("Missed", "Was due today, 9:00 AM")),
    ({"Late": (YESTERDAY, None, 1), "Essay": (TOMORROW, "08:00", 3)}, {"Late": "08 10:00"}, ("Essay", "Due tomorrow, 8:00 AM")),   # it has its day
    ({"Late": (YESTERDAY, None, 1), "Essay": (TOMORROW, None, 3)}, {"Late": "06 19:00"}, ("Late", "Was due yesterday")),
    ({"Essay": (TOMORROW, None, 1), "Talk": NO_DATE + (3,)}, {"Talk": "06 18:30"}, ("Talk", "Planned for 6:30 PM")),
    ({"Exam": ("2027-03-04", "10:00", 1), "Essay": ("2027-01-14", "10:00", 3)}, {}, ("Essay", "Due Jan 14, 10:00 AM")),            # soon beats important
    ({"Exam": ("2028-03-04", None, 1), "Talk": NO_DATE + (1,)}, {}, ("Exam", "Due Mar 4, 2028")),
    ({"Essay": ("2027-01-09", "08:00", 2), "Exam": ("2027-01-09", "17:00", 1)}, {}, ("Exam", "Due Saturday, 5:00 PM")),
    ({"Essay": ("2027-01-09", None, 1), "Talk": NO_DATE + (3,)}, {"Talk": "08 09:00"}, ("Talk", "No due date")),
    ({"Talk": NO_DATE + (2,), "Read": NO_DATE + (1, {"subject": "English", "estimated_minutes": 45})}, {}, ("Read", "No due date", "English", "45 min")),
    ({"Old": (LAST_WEEK, None, 1), "Talk": NO_DATE + (3,)}, {}, ("Talk", "No due date")),                  # what waits, waits
    ({"Dentist": (TODAY, "16:00", 1, {"origin": "google"}), "Class": (TODAY, "17:00", 1, {"subject": "Google Calendar"})}, {}, None),       # not work
    ({"Older": ("2026-12-03", None, 1), "Old": (LAST_WEEK, None, 1), "Newer": ("2027-01-01", None, 2)}, {}, ("Old", "Was due Dec 30, 2026")),
])
def test_one_task_to_start_with(first, tasks, blocks, answer):
    assert first(tasks, blocks) == answer


def test_what_has_to_be_done_before_comes_first(first):
    tasks = {"Final draft": (TODAY, "20:00", 1), "Outline": NO_DATE + (3,), "Sources": ("2027-02-01", None, 3), "Lab": (TODAY, "21:00", 1)}
    assert first(tasks, needs={"Final draft": "Outline"}) == ("Outline", "Needed for “Final draft”", "due today, 8:00 PM")
    assert first(tasks, needs={"Final draft": "Outline", "Outline": "Sources"}) == ("Sources", "Needed for “Final draft”", "due today, 8:00 PM")
    done = {**tasks, "Outline": NO_DATE + (3, {"completed": 1})}
    assert first(done, needs={"Final draft": "Outline"}) == ("Final draft", "Due today, 8:00 PM")
    steps = {"Write": ("Final draft", 0), "Find": ("Sources", 0)}
    assert first(tasks, needs={"steps": steps, "Write": "Find"})[0] == "Sources"
    assert first(tasks, needs={"steps": {**steps, "Find": ("Sources", 1)}, "Write": "Find"})[0] == "Final draft"        # what it needs of “Sources” is there
    circle = {"steps": {**steps, "Print": ("Final draft", 0), "Buy paper": ("Sources", 0)}, "Write": "Find", "Buy paper": "Print"}
    assert first(tasks, needs=circle) == ("Final draft", "Due today, 8:00 PM")                             # each has a step that needs the other


def test_a_block_at_a_time_that_nobody_can_read_is_no_block(today, seed):
    late = today.due("Essay", -1)
    seed.event(today.user_id, "Study: Essay", days_ahead(0)[:11] + "soon", days_ahead(1), source="ai", planner_task_id=late)
    assert today.part("startWith") == "Start with this Essay Was due yesterday · 30 min Start" and 'id="weekBody"' in today.page()


def test_the_clock_of_the_one_task_is_the_students(first):
    assert first({"Lab": (TODAY, "17:00", 3)}, use_24h=True) == ("Lab", "Due today, 17:00")
    assert first({"Talk": NO_DATE + (3,)}, {"Talk": "06 18:30"}, use_24h=True) == ("Talk", "Planned for 18:30")


# --------------------------------------------------------------------------- the page around it
@pytest.fixture
def today(make_client, seed):
    """A student for whom it is noon. ``today.due(title, days)`` adds a task, ``today.page()`` is the dashboard, and
    ``today.part("weekFix")`` what a reader sees of one part of it."""
    c = make_client(noon_zone())

    def due(title, days=None, **cols):
        date = None if days is None else (datetime.now(ZoneInfo(noon_zone())) + timedelta(days=days)).date().isoformat()
        return seed.task(c.user_id, title, due_date=date, **cols)
    c.due, c.page = due, lambda: c.raw.get("/dashboard").get_data(as_text=True)

    def part(name, page=None):
        inside = re.split(r'<[a-z]+ class="[^"]*" id="%s"[^>]*>|<[a-z]+ id="%s"[^>]*>' % (name, name), page or c.page())[1]
        return text(re.split(r'<(?:section|ul|p|div|aside)[^>]* id="(?:figures|weekStatus|weekBody|day-[\d-]+|inspector)"', inside)[0])
    c.part = part
    c.days = lambda: [text(day) for day in re.findall(r'<span class="wd-counts">(.*?)</span>\s*</button>', c.page(), re.S)]
    c.tasks = lambda: text(c.page().split('role="tabpanel"')[1].split('<div class="col tasks-col">')[1].split('<div class="col timeline-col">')[0])
    return c


def test_a_new_account_is_told_one_thing_to_do(today):
    assert today.part("startWith") == "Nothing here yet Add your first task above, or just start a focus session. Focus"
    assert today.part("weekFix") == ""                                                             # nothing to plan, so no button for it
    assert today.tasks() == "Tasks Open planner Nothing due today." and "Nothing on your calendar." in today.page()
    assert 'class="timeline"' not in today.page()                                                  # an empty day isn't a page of empty hours
    assert today.days() == ["Free"] * 7
    today.post(f"/planner/toggle/{today.due('Lab', 0)}", json={"completed": True})
    assert today.part("startWith").startswith("All done Add your next task above")


def test_a_day_says_what_is_in_it(today, seed):
    noon = datetime.now(timezone.utc)
    for days in 0, 1:
        seed.event(today.user_id, "Practice", *(f"{noon + timedelta(days=days, hours=h):%Y-%m-%d %H:%M:%S}" for h in (0, 1)), source="calendar")
    for days in 1, 2, 2:
        today.due("Lab", days)
    assert today.days() == ["1 event", "1 task · 1 event", "2 tasks"] + ["Free"] * 4
    today.post("/api/settings", json={"changes": {"dashboard_show_events": False}})
    assert today.days() == ["No tasks", "1 task", "2 tasks"] + ["No tasks"] * 4                      # (it isn't said that some are hidden, nor that it is free)


def test_the_task_of_the_card_is_not_listed_a_second_time(today, sql):
    lab, call = today.due("Lab", 0, estimated_minutes=20, subject="Chem"), today.due("Call", 0, due_time="23:58", estimated_minutes=5, priority=1)
    assert today.part("startWith") == "Start with this Call Due today, 11:58 PM · 5 min Start"
    assert today.tasks() == "Also today Open planner Due today · 20 min Lab Today · Chem · 20m medium"
    assert f'href="/focus?task_id={call}"' in today.page()
    today.post(f"/planner/toggle/{call}", json={"completed": True})                                # done: the next one moves up
    assert today.part("startWith") == "Start with this Lab Due today · Chem · 20 min Start" and today.tasks() == "Also today Open planner Nothing else for today."
    today.post("/api/settings", json={"changes": {"dashboard_show_ai_tip": False}})                # without the card, the list is complete
    assert 'id="startWith"' not in today.page() and today.tasks().startswith("Tasks Open planner Due today · 20 min Lab")
    today.post("/api/settings", json={"changes": {"dashboard_show_ai_tip": True}})
    sql("UPDATE planner_tasks SET due_date = NULL WHERE id = %s", lab)
    assert today.part("startWith") == "Start with this Lab No due date · Chem · 20 min Start" and "Nothing else for today." in today.tasks()


def test_the_bar_knows_what_the_planners_bar_knows(today, seed, sql):
    """The same parser reads both. Told the same, it makes the same task of the same line."""
    today.due("Lab", 0, subject="Biology")
    today.due("Vocabulary", -3, subject="Latin", completed=1)
    seed.task(today.user_id, "Find <b>sources</b>", parent_id=today.due("Essay", subject="art history"), subject="Library")
    sql.insert("user_schedule_prefs", returning="user_id", user_id=today.user_id, semester_start_date="2027-01-11")
    bar, planner = knows(today.page()), today.get("/planner/view").get_json()
    assert bar["courses"] == planner["courses"] == ["art history", "Biology"]
    assert bar["semester_start"] == planner["semester_start"] == "2027-01-11"
    assert sorted((t["id"], t["title"]) for t in bar["tasks"]) == sorted((t["id"], t["title"]) for t in planner["all_tasks"] if not t["completed"])
    assert [t["title"] for t in bar["tasks"]] == ["Lab", "Essay", "Find <b>sources</b>"]
    longest = [re.search(r'<input id="%s"[^>]* maxlength="(\d+)"' % name, page).group(1)
               for name, page in (("addInput", today.page()), ("plInput", today.raw.get("/planner").get_data(as_text=True)))]
    assert longest[0] == longest[1]


def test_hidden_events_stay_hidden(today, seed):
    noon = datetime.now(timezone.utc)
    seed.event(today.user_id, "Practice", f"{noon:%Y-%m-%d %H:%M:%S}", f"{noon + timedelta(hours=1):%Y-%m-%d %H:%M:%S}", source="calendar")
    assert "Practice" in today.page()
    today.post("/api/settings", json={"changes": {"dashboard_show_events": False}})
    assert "Practice" not in today.page() and "Calendar events are hidden." in today.page()


@pytest.mark.parametrize("events, hours, place", [
    ([("09:00", "09:50"), ("16:30", "17:10")], ["9 AM", "10 AM", "11 AM", "12 PM", "1 PM", "2 PM", "3 PM", "4 PM", "5 PM"], [(0, 48), (450, 38)]),
    ([("21:55", "22:00")], ["9 PM"], [(55, 26)]),                                                  # too short to click on otherwise
])
def test_a_day_is_as_long_as_its_events(workspace, events, hours, place):
    day = workspace(events=[("Class", *(datetime.fromisoformat(f"2027-01-04T{t}").replace(tzinfo=TZ).astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
                                        for t in span), 0) for span in events])["week"][0]
    assert [h["label"] for h in day["timeline"]["hours"]] == hours and [(e["top"], e["height"]) for e in day["events"]] == place
    assert day["timeline"]["height_px"] == max(60 * len(hours), *(top + height for top, height in place))
    assert day["timeline"]["now_px"] is None                                                       # 8 AM is before the first one


def test_the_line_for_now_is_drawn_only_within_the_day(workspace):
    monday, tuesday = workspace(events=[("Early", "2027-01-04 12:15:00", "2027-01-04 14:00:00", 0), ("Class", "2027-01-05 12:15:00", "2027-01-05 14:00:00", 0)])["week"][:2]
    assert monday["timeline"]["now_px"] == 60 and tuesday["timeline"]["now_px"] is None            # it is 8 AM, and it begins at 7


def test_times_follow_the_students_clock_everywhere(client, app):
    def shown(*values):
        with app.test_request_context("/"):
            session["user_id"], session["sv"] = client.user_id, 0
            return [render_template_string("{{ value | clock }}", value=v) for v in values]
    odd = datetime(2027, 1, 4, 9, 5)
    assert shown("17:30", "09:05:00", odd, "soon", "", None) == ["5:30 PM", "9:05 AM", "9:05 AM", "soon", "", ""]
    client.post("/api/settings", json={"changes": {"time_format": "24h"}})
    assert shown("17:30", odd, "soon") == ["17:30", "09:05", "soon"]

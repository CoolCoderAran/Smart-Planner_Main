"""Browser-logic suites in jsdom (tests/e2e/jsdom/*.test.js): the real static JS (calendar.js,
shell.js, dashboard.js, onboarding.js, tour.js + vendored Driver.js) against real server-rendered
pages and real recorded API payloads. The fixtures are generated here from the session database
(this replaces the three manual tests/browser/dump_*.py steps)."""
import json
import os
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

import ai
import calendar_engine as eng
import db
import openai_client
import syllabus_ingest
from support.clock import noon_zone
from support.fakes import FakeOpenAI, completion
from support.node import E2E, checks_from, run_node
from support.samples import RULES, SYLLABUS_EXTRACTION

TZ = ZoneInfo("America/New_York")


def signed_in(app, uid, csrf="T"):
    c = app.test_client()
    with c.session_transaction() as s:
        s.update(user_id=uid, username=f"user{uid}", sv=0, csrf_token=csrf)
    return c


def write_calendar_fixtures(out, app, sql, make_user, monkeypatch):
    """The real /calendar page + feed/connections/stats/subscription payloads for a student with
    three connections in different states and events covering every badge and edge case."""
    monkeypatch.setenv("APP_BASE_URL", "https://sp.example.com")
    monkeypatch.delenv("MS_CLIENT_ID", raising=False)
    monkeypatch.delenv("GOOGLE_CLIENT_ID", raising=False)
    uid = make_user("America/New_York", email_verified=True)
    today = datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0)

    def utc(dt):
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    def at(day_off, h, m=0):
        return today + timedelta(days=day_off, hours=h, minutes=m)
    with app.app_context():
        cn = db.get_db()
        conns = {
            "google": eng.create_connection(cn, uid, "google", "primary", display_name="Google Calendar", account_label="stu@gmail.com",
                                            access_token="a", refresh_token="b", expires_in=3600, scope="x", can_write=True),
            "apple": eng.create_connection(cn, uid, "apple", "https://p01/cal/home/", display_name="iCloud Home",
                                           account_label="me@icloud.com", credentials={"username": "me@icloud.com", "password": "pw"},
                                           can_write=True),
            "ics": eng.create_connection(cn, uid, "ics", "feed1", display_name="Canvas", source_url="https://canvas.example/f.ics"),
        }

    def states():
        sql("UPDATE calendar_connections SET status='connected', last_error=NULL, "
            "last_synced_at=(now() at time zone 'utc') - interval '2 minutes' WHERE id = %s", conns["google"])
        sql("UPDATE calendar_connections SET status='error', last_error='iCloud is busy right now. We will retry shortly.' "
            "WHERE id = %s", conns["apple"])
        sql("UPDATE calendar_connections SET status='connected', last_error=NULL, "
            "last_synced_at=(now() at time zone 'utc') - interval '3 hours' WHERE id = %s", conns["ics"])
    states()

    def ev(title, start, end, **kw):
        cols = dict(user_id=uid, title=title, start_time=utc(start) if hasattr(start, "hour") else start,
                    end_time=utc(end) if hasattr(end, "hour") else end, is_all_day=0, source="calendar", provider="local",
                    sync_status="local", is_sample=False, connection_id=None, external_id=None, location="", description="",
                    conflict_note=None, sync_error=None)
        cols.update(kw)
        return sql.insert("events", **cols)
    ids = {"local": ev("Study group", at(0, 14), at(0, 15), location="Library", description="Chem ch. 7"),
           "a": ev("Overlap A", at(1, 10), at(1, 12)), "b": ev("Overlap B", at(1, 11), at(1, 13)),
           "google": ev("Google dentist", at(0, 9), at(0, 10), source="google", provider="google", connection_id=conns["google"],
                        external_id="g1", sync_status="synced"),
           "ics": ev("Essay due (Canvas)", at(2, 9), at(2, 10), source="ics", provider="ics", connection_id=conns["ics"],
                     external_id="c1", sync_status="synced"),
           "sample": ev("AP Chemistry (class)", at(0, 11), at(0, 11, 50), is_sample=True, location="Rm 12"),
           "conflict": ev("Moved lab", at(3, 15), at(3, 16), source="google", provider="google", connection_id=conns["google"],
                          external_id="g2", sync_status="conflict",
                          conflict_note="A newer change on Google Calendar replaced your unsynced edit."),
           "pending": ev("Queued session", at(3, 9), at(3, 10), sync_status="pending"),
           "allday": ev("Reading week", (today + timedelta(days=4)).strftime("%Y-%m-%d"),
                        (today + timedelta(days=5)).strftime("%Y-%m-%d"), is_all_day=1),
           "xss": ev("<img src=x onerror=window.__xss=1>", at(4, 13), at(4, 14))}
    tid = sql.insert("planner_tasks", user_id=uid, title="Lab report", due_date=today.strftime("%Y-%m-%d"), due_time="17:00",
                     estimated_minutes=60, priority=1, subject="Chem", completed=0, is_deleted=0)
    cl = signed_in(app, uid)
    html = cl.get("/calendar").get_data(as_text=True)
    cl.get("/api/calendar/connections")            # opening the calendar refreshes stale connections; absorb, then restore
    states()
    start = (today - timedelta(days=40)).astimezone(timezone.utc).isoformat()
    end = (today + timedelta(days=60)).astimezone(timezone.utc).isoformat()
    api = {"feed": cl.get(f"/api/calendar/feed?start={start}&end={end}").get_json(),
           "connections": cl.get("/api/calendar/connections").get_json(),
           "stats": cl.get("/api/calendar/stats").get_json(), "subscription": cl.get("/api/calendar/subscription").get_json(),
           "ids": {**ids, "task": tid, **{"conn_" + k: v for k, v in conns.items()}}, "today": today.strftime("%Y-%m-%d")}
    json.dump(api, open(os.path.join(out, "cal_api.json"), "w"), default=str)
    open(os.path.join(out, "cal_page.html"), "w").write(html)


def write_dashboard_pages(out, app, sql):
    """The dashboard for a brand-new student, with sample data, and after clearing it."""
    sql("DELETE FROM auth_throttle")
    c = app.test_client()
    c.get("/signup")

    def token():
        with c.session_transaction() as s:
            return s["csrf_token"]
    email = f"dom-{datetime.now().timestamp():.0f}@dom.test"
    c.post("/signup", data={"email": email, "password": "Str0ng-Passw0rd!", "timezone": "America/New_York"},
           headers={"X-CSRF-Token": token(), "X-Requested-With": "XMLHttpRequest"})

    def dump(name):
        open(os.path.join(out, name), "w").write(c.get("/dashboard").get_data(as_text=True))
    dump("dom_new.html")
    c.post("/api/onboarding/complete", json={"study_mode": "finals_crunch"}, headers={"X-CSRF-Token": token()})
    dump("dom_sample.html")
    c.post("/api/onboarding/clear-sample", json={}, headers={"X-CSRF-Token": token()})
    dump("dom_clear.html")


def write_rebalance_round_trip(out, app, sql, make_user):
    """The dashboard before, the real /api/intelligence/rebalance preview and /apply, and after."""
    uid = make_user()
    for title, days, minutes in [("Essay draft", 3, 120), ("Problem set 5", 2, 90), ("Lab report", 5, 60)]:
        sql.insert("planner_tasks", user_id=uid, title=title, priority=1, estimated_minutes=minutes,
                   due_date=(datetime.now(timezone.utc).date() + timedelta(days=days)).isoformat())
    c = signed_in(app, uid, "dom-csrf")
    headers = {"X-CSRF-Token": "dom-csrf", "X-Requested-With": "XMLHttpRequest"}
    open(os.path.join(out, "rebal_before.html"), "w").write(c.get("/dashboard").get_data(as_text=True))
    preview = c.post("/api/intelligence/rebalance", json={"horizon_days": 7}, headers=headers).get_json()
    applied = c.post("/api/intelligence/rebalance/apply", headers=headers,
                     json={"proposal_id": preview["proposal_id"], "option": preview["best"]}).get_json()
    open(os.path.join(out, "rebal_after.html"), "w").write(c.get("/dashboard").get_data(as_text=True))
    json.dump({"preview": preview, "apply": applied}, open(os.path.join(out, "rebal_api.json"), "w"), default=str)
    assert applied["created"] >= 1


def write_energy_round_trip(out, app, sql, make_user):
    """The dashboard of a student with two study blocks this afternoon, before and after a low day was picked, and the answers."""
    uid, today = make_user(noon_zone()), datetime.now(ZoneInfo(noon_zone())).replace(minute=0, second=0, microsecond=0)
    for title, hour, minutes in (("Essay draft", 16, 50), ("Vocabulary", 18, 20)):
        start = today.replace(hour=hour).astimezone(timezone.utc)
        task = sql.insert("planner_tasks", user_id=uid, title=title, estimated_minutes=minutes, due_date=(today + timedelta(days=5)).date().isoformat())
        sql.insert("events", user_id=uid, title=f"Study: {title}", source="ai", planner_task_id=task, start_time=start.strftime("%Y-%m-%d %H:%M:%S"),
                   end_time=(start + timedelta(minutes=minutes)).strftime("%Y-%m-%d %H:%M:%S"))
    c, headers = signed_in(app, uid), {"X-CSRF-Token": "T", "X-Requested-With": "XMLHttpRequest"}
    open(os.path.join(out, "energy_before.html"), "w").write(c.get("/dashboard").get_data(as_text=True))
    low = c.post("/api/energy", json={"level": "low"}, headers=headers).get_json()
    open(os.path.join(out, "energy_low.html"), "w").write(c.get("/dashboard").get_data(as_text=True))
    back = c.post("/api/energy", json={"level": None}, headers=headers).get_json()
    assert low["energy"]["undo"] and back["energy"] is None
    json.dump({"low": low, "back": back}, open(os.path.join(out, "energy_api.json"), "w"))


def write_planner_fixtures(out, app, sql, make_user):
    """The real /planner page of a student with a planned task that another one waits for, a repeating one and a project
    with two steps; what the page loads; and a rescue plan before and after it was applied."""
    uid = make_user("America/New_York")
    today = datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0)

    def task(title, days=None, **cols):
        return sql.insert("planner_tasks", user_id=uid, title=title, estimated_minutes=50,
                          due_date=None if days is None else (today + timedelta(days=days)).strftime("%Y-%m-%d"), **cols)
    ids = {"essay": task("Essay", 1, priority=1, subject="English"), "read": task("Read", 2, priority=2),
           "plain": task("Plain task", 5, priority=2), "weekly": task("Weekly review", 4, priority=3, recurrence="weekly:mon"),
           "project": task("Project", 6, priority=2)}
    task("Step one", parent_id=ids["project"], completed=1)
    task("Step two", parent_id=ids["project"])
    sql.insert("task_dependencies", returning="task_id", user_id=uid, task_id=ids["read"], depends_on_task_id=ids["essay"])
    start = (today + timedelta(days=1, hours=14)).astimezone(timezone.utc)
    sql.insert("events", user_id=uid, title="Study: Essay", start_time=start.strftime("%Y-%m-%d %H:%M:%S"), source="ai",
               end_time=(start + timedelta(minutes=50)).strftime("%Y-%m-%d %H:%M:%S"), planner_task_id=ids["essay"])
    c, headers = signed_in(app, uid), {"X-CSRF-Token": "T", "X-Requested-With": "XMLHttpRequest"}
    open(os.path.join(out, "planner_page.html"), "w").write(c.get("/planner").get_data(as_text=True))
    api = {"ids": ids, "view": c.get("/planner/view").get_json(), "rules": c.get("/planner/insights/rules").get_json(),
           "risk": c.get("/api/risk/summary?compact=1").get_json(),
           "details": {tid: c.get(f"/planner/task/{tid}/details").get_json() for tid in ids.values()},
           "rescue": c.post("/api/rescue/propose", json={}, headers=headers).get_json()}
    api["risk"]["summary"]["rescue_recommended"] = True
    plan = api["rescue"]["plans"][2]
    api["rescued"] = c.post("/api/rescue/apply", headers=headers,
                            json={"proposal_id": api["rescue"]["proposal_id"], "plan": plan["key"]}).get_json()
    assert api["rescued"]["revision_id"] and ids["plain"] in {b["task_id"] for b in plan["option"]["blocks"]}
    json.dump(api, open(os.path.join(out, "planner_api.json"), "w"), default=str)


def write_reset_fixtures(out, app, sql, make_user):
    """The real /weekly-reset page of a student with three tasks left over, before and after one of them was moved."""
    uid = make_user("America/New_York", onboarding_completed=True)
    today = datetime.now(TZ).date()
    ids = [sql.insert("planner_tasks", user_id=uid, title=title, due_date=(today - timedelta(days=days)).isoformat(), due_time="17:00")
           for title, days in (("Old poem", 8), ("Older poem", 9), ("Oldest poem", 10))]
    c = signed_in(app, uid)
    open(os.path.join(out, "reset_before.html"), "w").write(c.get("/weekly-reset").get_data(as_text=True))
    answer = c.post("/weekly-reset", json={"move": [ids[1]]}, headers={"X-CSRF-Token": "T", "X-Requested-With": "XMLHttpRequest"}).get_json()
    open(os.path.join(out, "reset_after.html"), "w").write(c.get("/weekly-reset").get_data(as_text=True))
    assert answer["left"] == 2
    json.dump({"answer": answer, "id": ids[1], "moved": "Older poem"}, open(os.path.join(out, "reset_api.json"), "w"))


def write_assistant_fixtures(out, app, sql, make_user, mp):
    """The real /ai page of a student with two conversations (the newer one with proposals), a rule, plans, a syllabus with an item
    that is over, and three changes, one of them undone. And of a new student, with and without an AI service."""
    def page(name, client):
        open(os.path.join(out, name), "w").write(client.get("/ai").get_data(as_text=True))
    page("assistant_off.html", signed_in(app, make_user("America/New_York")))
    mp.setenv("OPENAI_API_KEY", "x")
    page("assistant_new.html", signed_in(app, make_user("America/New_York")))
    uid, headers = make_user("America/New_York"), {"X-CSRF-Token": "T", "X-Requested-With": "XMLHttpRequest"}
    c, today = signed_in(app, uid), datetime.now(TZ).date()
    for title, days, minutes in (("Essay draft", 4, 120), ("Problem set 5", 3, 90), ("Lab report", 5, 60)):
        sql.insert("planner_tasks", user_id=uid, title=title, subject="Math", estimated_minutes=minutes, due_date=(today + timedelta(days=days)).isoformat())
    call = lambda url, body: c.post(url, json=body, headers=headers).get_json()                                             # noqa: E731
    call("/api/rules", {"lisp_code": RULES["no_morning_math"]})
    for days in range(1, 7):                    # they usually study an hour and a half a day
        when = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
        sql.insert("focus_sessions", user_id=uid, status="completed", duration_minutes=90, started_at=when, completed_at=when)

    task = dict(subject=None, due_date=None, due_time=None, estimated_minutes=30, priority=2)
    says = [ai.TerraReply(message="It is on Friday.", suggested_actions=[], proposed_schedule=[], proposed_tasks=None),
            ai.TerraReply(message="Two steps.", suggested_actions=["Make it three"], proposed_tasks=[
                dict(task, title="Outline", subject="English", due_date="2030-01-02", due_time="17:00", estimated_minutes=90, priority=1), dict(task, title="Draft")],
                proposed_schedule=[dict(task_id=None, title="Write", date="2030-01-03", start_time="16:00", end_time="18:00")])]
    past = today - timedelta(days=9)            # (the AI's own dates in the sample are from January 2026, so they stay out)
    syllabus = {**SYLLABUS_EXTRACTION, "items": [dict(
        item, due_date=None, subtasks=[dict(s, due_date=None) for s in item["subtasks"]],
        due_expression=f"{past:%B} {past.day}" if item["ref"] == "t4" else item["due_expression"]) for item in SYLLABUS_EXTRACTION["items"]]}
    replies = {ai.TerraReply: iter(says), syllabus_ingest.SyllabusExtraction: iter([syllabus_ingest.SyllabusExtraction.model_validate(syllabus)])}
    mp.setattr(openai_client, "get_client", lambda: FakeOpenAI(parse_fn=lambda **kw: completion(parsed=next(replies[kw["response_format"]]))))
    for question in "When is my exam?", "Break down my essay":
        call("/api/ai/chat", {"query": question})
    threads = c.get("/api/ai/threads").get_json()
    page("assistant_page.html", c)
    api = {"threads": threads, "messages": {t["id"]: c.get(f"/api/ai/threads/{t['id']}/messages").get_json() for t in threads["threads"]},
           "preferences": c.get("/api/intelligence/preferences").get_json(), "plan": call("/api/intelligence/rebalance", {"horizon_days": 7})}
    api["used"] = call("/api/intelligence/rebalance/apply", {"proposal_id": api["plan"]["proposal_id"]})
    api["syllabus"] = call("/api/intelligence/ingest", {"text": "PSYC 101. Problem Set 1 is due Friday."})
    api["added"] = call("/api/intelligence/ingest/apply", {"proposal_id": api["syllabus"]["proposal_id"], "refs": ["t1", "t2", "t3", "t5"]})
    call(f"/api/intelligence/revisions/{call('/planner/accept-proposal', {'title': 'Spare'})['revision_id']}/undo", {})
    api["revisions"] = c.get("/api/intelligence/revisions").get_json()
    assert len(api["revisions"]["revisions"]) == 3 and [t["message_count"] for t in threads["threads"]] == [2, 2]
    json.dump(api, open(os.path.join(out, "assistant_api.json"), "w"), default=str)


def write_settings_fixtures(out, app, sql, make_user):
    """The real /settings page of a student with a password, a Google calendar and a school feed that broke; the answers to a wrong
    and to the right password for a new address; and the page of a student who logs in with Google."""
    from werkzeug.security import generate_password_hash
    uid, error = make_user("America/New_York", password_hash=generate_password_hash("right"), email_verified=True), "The school’s server didn’t answer."
    with app.app_context():
        cn = db.get_db()
        eng.create_connection(cn, uid, "google", "primary", display_name="Google Calendar", access_token="a", refresh_token="b", expires_in=3600, scope="x", can_write=True)
        feed = eng.create_connection(cn, uid, "ics", "feed", display_name="Canvas", source_url="https://canvas.example/f.ics")
        cn.commit()
    sql("UPDATE calendar_connections SET last_synced_at = now() AT TIME ZONE 'utc' WHERE user_id = %s", uid)
    sql("UPDATE calendar_connections SET status = 'error', last_error = %s WHERE id = %s", error, feed)
    c, headers = signed_in(app, uid), {"X-CSRF-Token": "T", "X-Requested-With": "XMLHttpRequest"}
    open(os.path.join(out, "settings_page.html"), "w").write(c.get("/settings").get_data(as_text=True))
    api = {"settings": c.get("/api/settings").get_json()["settings"], "usage": c.get("/api/settings/usage").get_json(),
           "connections": c.get("/api/calendar/connections").get_json(), "feed_error": error}
    move = lambda password: c.post("/api/settings", json={"changes": {"email": f"moved-{uid}@example.com"}, "password": password}, headers=headers)      # noqa: E731
    api["wrong"], api["saved"] = move("nope").get_json(), {**move("right").get_json(), "confirmation_sent": True}
    assert api["wrong"]["code"] == "WRONG_PASSWORD" and api["saved"]["success"] and api["settings"]["theme"] == "obsidian"
    json.dump(api, open(os.path.join(out, "settings_api.json"), "w"), default=str)
    google = signed_in(app, make_user("America/New_York", password_set=False, google_sub=f"sub-{uid}"))
    open(os.path.join(out, "settings_google.html"), "w").write(google.get("/settings").get_data(as_text=True))


def write_focus_fixtures(out, app, sql, make_user):
    """The real /focus page of a student with a study block that is longer than its task, a pace in English Literature and three
    finished sessions; the answers around a session; and the Planner's page for the sign of a running session."""
    here = noon_zone()
    uid, now = make_user(here, onboarding_completed=True), datetime.now(timezone.utc)
    call, essay, read = (sql.insert("planner_tasks", user_id=uid, title=title, subject=subject, estimated_minutes=minutes, completed=done)
                         for title, subject, minutes, done in (("Call family", "Personal", 15, 0), ("Essay", "English Literature", 60, 0), ("Read chapter 1", "English Literature", 60, 1)))
    text = lambda moment: moment.strftime("%Y-%m-%d %H:%M:%S")      # noqa: E731
    sql.insert("events", user_id=uid, title="Study: Call family", start_time=text(now + timedelta(hours=2)), end_time=text(now + timedelta(hours=2, minutes=20)), source="ai", planner_task_id=call)
    for task, day, minutes, mode, note in ((essay, "2027-01-04", 75, "flowtime", "Good start"), (read, "2027-01-03", 150, "deepwork", "First line\nand a second one"), (None, "2027-01-02", 25, "pomodoro", "")):
        sql.insert("focus_sessions", user_id=uid, task_id=task, status="completed", duration_minutes=minutes, mode=mode, note=note,
                   started_at=f"{day} 12:00:00" if here == "Etc/GMT" else text(datetime.fromisoformat(day).replace(hour=12, tzinfo=ZoneInfo(here)).astimezone(timezone.utc)),
                   completed_at=f"{day} 12:00:00" if here == "Etc/GMT" else text(datetime.fromisoformat(day).replace(hour=12, tzinfo=ZoneInfo(here)).astimezone(timezone.utc)))
    c, headers = signed_in(app, uid), {"X-CSRF-Token": "T", "X-Requested-With": "XMLHttpRequest"}
    get = lambda path: c.get(path, headers=headers).get_json()      # noqa: E731
    open(os.path.join(out, "focus_page.html"), "w").write(c.get("/focus").get_data(as_text=True))
    api = {path: get(path) for path in ("/focus/cockpit", "/get_study_stats", "/get_recent_sessions")}
    api.update(task=essay, with_task=get(f"/focus/cockpit?task_id={essay}"))
    api["/get_study_stats"].update(current_streak=1, best_streak=1, today_minutes=0, total_minutes=2598)
    api["started"] = c.post("/focus/start", json={"task_id": essay, "planned_minutes": 25}, headers=headers).get_json()
    beat = c.post("/focus/heartbeat", json={"session_id": api["started"]["session_id"], "active_seconds": 1}, headers=headers).get_json()
    api["active"] = get("/focus/active")["active"]
    assert api["started"]["now"] and beat["session"].keys() == api["active"].keys() and api["active"]["title"] == "Essay"
    planner = c.get("/planner").get_data(as_text=True)
    assert 'id="focusPill"' in planner and "&#34;title&#34;: &#34;Essay&#34;" in planner
    open(os.path.join(out, "focus_pill.html"), "w").write(planner)
    json.dump(api, open(os.path.join(out, "focus_api.json"), "w"), default=str)


@pytest.fixture(scope="module")
def fixtures(app, sql, make_user, tmp_path_factory):
    out = str(tmp_path_factory.mktemp("jsdom"))
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("OPENAI_API_KEY", "x")
        write_calendar_fixtures(out, app, sql, make_user, mp)
        write_dashboard_pages(out, app, sql)
        mp.delenv("OPENAI_API_KEY")
        write_rebalance_round_trip(out, app, sql, make_user)
        write_energy_round_trip(out, app, sql, make_user)
        write_planner_fixtures(out, app, sql, make_user)
        write_reset_fixtures(out, app, sql, make_user)
        write_settings_fixtures(out, app, sql, make_user)
        write_focus_fixtures(out, app, sql, make_user)
        write_assistant_fixtures(out, app, sql, make_user, mp)
    return out


@pytest.mark.parametrize("suite, minimum", [("calendar", 150), ("onboarding_tour", 65), ("dashboard_rebalance", 85), ("dashboard_panel", 34), ("planner", 185), ("retention", 27),
                                            ("assistant", 74), ("settings", 37), ("focus", 75)])
def test_jsdom_suite(node, jsdom_node, fixtures, suite, minimum):
    env = dict(jsdom_node, SYLLABIX_JSDOM_FIXTURES=fixtures)
    code, stdout, stderr = run_node(node, os.path.join(E2E, "jsdom", f"{suite}.test.js"), env=env, timeout=180)
    passed, failed = checks_from(stdout)
    assert code == 0 and not failed, "\n".join(failed) or stderr[-1500:]
    assert len(passed) >= minimum, f"only {len(passed)} checks ran"

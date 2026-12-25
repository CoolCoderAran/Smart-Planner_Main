"""The sample semester (backend/sample_seeder.py with ``semester=True``) on real PostgreSQL: whatever day a
student signs up, the Planner, Focus Mode, Rescue My Week and Analytics have something to show; seeding is
idempotent and atomic; clearing takes all of it and nothing of the student's own; it earns no badges, stays
out of connected calendars and hands over to the student's own focus history; ``flask seed-demo``.

The dates come from the real clock, so what can depend on the weekday or the hour is tried on the last
Monday, Tuesday, ... at fixed hours."""
import re
import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

import app as appmod
import calendar_engine
import cognitive_api
import crisis_recovery
import db
import rebalance
import rules_api
import sample_seeder
import scheduling_data
import telemetry_engine
import terra_context
from support.plans import validate_plan

TZ = ZoneInfo("America/New_York")
MODES = ["finals_crunch", "daily_flow", "balanced"]
OWN_RULE = '(defrule no-late-calculus :soft "Mine." (task slot) 1)'
TABLES = ("planner_tasks", "events", "focus_sessions", "symbolic_rules", "fsrs_states", "task_dependencies")


@pytest.fixture
def newcomer(make_client):
    """A student who has just signed up."""
    return make_client("America/New_York", onboarding_completed=False)


@pytest.fixture
def rows(sql):
    """How many rows a student has in each table a semester writes to."""
    return lambda user_id: {t: sql.scalar(f"SELECT COUNT(*) FROM {t} WHERE user_id = %s", user_id) for t in TABLES}


def choose(client, mode="balanced", **more):
    return client.post("/api/onboarding/complete", {"study_mode": mode, "sample": "semester", **more}).get_json()


def last(weekday, hour):
    """The last Monday (0), Tuesday, ... at this hour in New York."""
    now = datetime.now(TZ)
    day = now.date() - timedelta(days=(now.weekday() - weekday - 1) % 7 + 1)
    return datetime(day.year, day.month, day.day, hour, 20, tzinfo=TZ)


def seed_at(make_user, mode, now, horizon=None):
    """A semester seeded at ``now`` -> what the scheduler sees of it at that moment."""
    user_id = make_user(TZ.key)
    with db.get_pool().connection() as conn:
        assert sample_seeder.seed_sample_week(user_id, mode, conn=conn, now=now, semester=True)["seeded"]
        rules, warnings = rules_api.active_rules(conn, user_id)
        assert len(rules) == 3 and not warnings
        return (user_id, rules, *scheduling_data.load_inputs(conn, user_id, now=now, overrides={"horizon_days": horizon}))


# --------------------------------------------------------------------------- what a new student sees
def test_a_new_student_finds_every_page_alive(newcomer, sql):
    assert newcomer.get("/planner/view").get_json()["sustainable_source"] == "default"    # nothing learned yet, and remembered as such
    reply = choose(newcomer)
    assert reply["success"] and reply["start_tour"] and reply["sample"]["seeded"] and reply["sample"]["rules"] == 3
    assert reply["sample"] == {"seeded": True, "rules": 3, **{
        key: sql.scalar(f"SELECT COUNT(*) FROM {table} WHERE user_id = %s AND is_sample", newcomer.user_id)
        for key, table in (("tasks", "planner_tasks"), ("events", "events"), ("focus_sessions", "focus_sessions"))}}

    # Planner: work that waits for other work, study blocks, rules, a reason to press "Rescue my week"
    view = newcomer.get("/planner/view").get_json()
    open_tasks = {t["title"]: t for t in view["tasks"] if not t["completed"]}
    assert [d["title"] for d in open_tasks["Research paper: final version"]["blocked_by"]] == [
        "Research paper: first draft", "Research paper: works cited page"]
    assert sum(1 for t in open_tasks.values() if t["blocked_by"]) == 9 and sum(1 for t in open_tasks.values() if t["is_overdue"]) == 1
    assert len(view["tasks"]) - len(open_tasks) >= 40 and len(view["courses"]) == 6 and view["sustainable_source"] == "learned"
    assert {r["name"]: (r["kind"], r["is_active"]) for r in newcomer.get("/api/rules").get_json()["rules"]} == {
        "no-late-calculus": ("hard", True), "friday-evenings-off": ("hard", True), "p1-in-my-best-hours": ("soft", True)}
    risk = newcomer.get("/api/risk/summary").get_json()["summary"]
    assert risk["rescue_recommended"] and risk["at_risk"] >= 2 and risk["bottlenecks"] >= 2
    assert re.search(r"^\d+ deadlines at risk; \d bottlenecks$", risk["headline"])

    # Focus Mode: the next study blocks
    queue = newcomer.get("/focus/cockpit").get_json()["queue"]
    assert queue and any(item["source"] == "mcts" for item in queue)

    # Analytics: four weeks, the pace of every course, the best hours, memory
    page = newcomer.get("/api/analytics/summary?range=30d").get_json()
    pace = {c["name"]: c["learned_multiplier"] for c in page["calibration"]["courses"]}
    assert pace["Calculus BC"] > pace["AP Chemistry"] > 1.1 > pace["US History"] > 0.975 > pace["English Literature"]
    assert len(page["calibration"]["insights"]) == 3
    assert page["energy"]["ready"] and page["energy"]["peak"]["label"] == "4–6 PM"
    assert page["heatmap"]["active_days"] >= 27 and page["kpis"]["streak"]["current"] >= 27
    assert 70 <= page["kpis"]["on_time"]["rate"] < 100 and page["kpis"]["focus"]["hours"] > 30
    assert [(u["title"], u["next_label"], u["level"]) for u in page["retention"]["units"]] == [
        ("AP Calculus mock exam", "due now", "ok"), ("AP Chemistry mock exam", "in 3 days", "strong"),
        ("Spanish oral exam", "in 14 days", "strong")]
    for path in ("/dashboard", "/planner", "/calendar", "/study", "/analytics", "/ai", "/settings"):
        assert newcomer.raw.get(path, follow_redirects=True).status_code == 200, path


@pytest.mark.parametrize("weekday", range(7))
@pytest.mark.parametrize("mode", MODES)
def test_every_day_of_the_week_starts_with_a_full_week_and_a_valid_plan(make_user, sql, mode, weekday):
    now = last(weekday, (3 * weekday + 7 * MODES.index(mode)) % 24)                       # from half past midnight to 11 PM
    user_id, _rules, tasks, events, existing, cfg, meta = seed_at(make_user, mode, now)
    risk = crisis_recovery.forecast(tasks, events, cfg, sustainable_minutes=meta["sustainable_daily_minutes"],
                                    planned_by_day=cognitive_api._planned_by_day(existing, TZ))["summary"]
    assert risk["rescue_recommended"] and risk["at_risk"] >= 2 and risk["bottlenecks"] >= 2, risk
    assert risk["spike_days"] == 0, risk                                                  # Syllabix never plans more than the student's limit

    # the study blocks of the next two days: in free time, steps in order, the hard rules kept
    planned = sql("""SELECT e.start_time AS s, e.end_time AS e, e.is_sample, t.id, t.title, t.subject FROM events e
                       JOIN planner_tasks t ON t.id = e.planner_task_id WHERE e.user_id = %s ORDER BY e.start_time""", user_id)
    blocks = [{"task_id": b["id"], "title": b["title"], "subject": b["subject"],
               **{key: datetime.fromisoformat(b[key[0]]).replace(tzinfo=timezone.utc).astimezone(TZ).isoformat()
                  for key in ("start", "end")}} for b in planned]
    assert len(blocks) >= 2 and all(b["is_sample"] for b in planned)
    due = {t.id: t.deadline for t in tasks}                                               # none of it comes too late
    assert [b["title"] for b in blocks if due[b["task_id"]] and datetime.fromisoformat(b["end"]) > due[b["task_id"]]] == []
    assert validate_plan({"blocks": blocks}, tasks, events, cfg) == []
    for b in blocks:
        begin, end = datetime.fromisoformat(b["start"]), datetime.fromisoformat(b["end"])
        assert begin < now + timedelta(days=sample_seeder.PLANNED_DAYS), b
        assert b["subject"] != "Calculus BC" or end.hour * 60 + end.minute <= 20 * 60, b
        assert begin.weekday() != 4 or end.hour * 60 + end.minute <= 18 * 60, b

    # the history: over before now, one session at a time, nothing older than four weeks
    history = sql("SELECT started_at AS s, completed_at AS e FROM focus_sessions WHERE user_id = %s ORDER BY started_at", user_id)
    utc_now = now.astimezone(timezone.utc).replace(tzinfo=None)
    assert all(a["e"] <= b["s"] for a, b in zip(history, history[1:])) and history[-1]["e"] < utc_now
    assert utc_now - timedelta(days=29) < history[0]["s"] < utc_now - timedelta(days=26)


@pytest.mark.parametrize("mode", MODES)
def test_rescue_offers_three_different_ways_out(make_user, monkeypatch, mode):
    monkeypatch.setattr(crisis_recovery, "RESCUE_ITERATIONS", 40)
    monkeypatch.setattr(crisis_recovery, "RESCUE_BUDGET_MS", 60_000)                      # as many as that on any computer
    _user, rules, tasks, events, existing, cfg, meta = seed_at(make_user, mode, last(1, 16), horizon=7)
    plans = {p["key"]: p for p in crisis_recovery.propose(tasks, events, cfg, existing=existing, rules=rules,
                                                          sustainable_minutes=meta["sustainable_daily_minutes"])}
    churn, calm, sprint = (plans[key]["metrics"] for key in ("minimal_churn", "protected", "sprint"))
    assert churn["moved_blocks"] == 0
    assert calm["peak_daily_minutes"] < min(churn["peak_daily_minutes"], sprint["peak_daily_minutes"])
    assert sprint["p1_missed"] <= min(churn["p1_missed"], calm["p1_missed"]) and sprint["missed_minutes"] < calm["missed_minutes"]
    assert plans["sprint"]["overridden_rules"] == ["p1-in-my-best-hours"]
    assert all(validate_plan(p["option"], tasks, events, cfg) == [] for p in plans.values())
    assert sum(p["pareto_optimal"] for p in plans.values()) >= 2


def test_the_ai_gets_a_short_summary_of_it(newcomer, app):
    choose(newcomer, "finals_crunch")
    with app.app_context():
        prompt = terra_context.build_terra_context(newcomer.user_id)["prompt"]
    assert "Chemistry final: study guide" in prompt and "SAMPLE data" in prompt and len(prompt) < 3000


# --------------------------------------------------------------------------- once, or not at all
def test_a_double_click_seeds_one_semester(make_user, rows, at_once):
    user_id = make_user(TZ.key)
    results = at_once(*[lambda: sample_seeder.seed_sample_week(user_id, "balanced", semester=True)] * 2)
    assert sorted(r["seeded"] for r in results) == [False, True]
    before = rows(user_id)
    assert before["symbolic_rules"] == 3 and before["fsrs_states"] == 3 and before["task_dependencies"] == 10
    assert sample_seeder.seed_sample_week(user_id, "daily_flow", semester=True)["reason"] == "already_seeded"
    assert rows(user_id) == before


def test_a_failure_in_the_very_last_step_leaves_nothing_behind(newcomer, rows, sql, monkeypatch):
    def broken(*_args):
        raise RuntimeError("no plan today")
    monkeypatch.setattr(rebalance, "add_blocks", broken)
    reply = choose(newcomer)
    assert reply["success"] and reply["sample"] == {"seeded": False} and not reply["has_sample_data"]
    assert rows(newcomer.user_id) == dict.fromkeys(TABLES, 0)
    assert sql.scalar("SELECT onboarding_completed FROM users WHERE id = %s", newcomer.user_id)       # not trapped in the dialog


@pytest.mark.parametrize("sample", ["week", "year", 5, None])
def test_the_semester_has_to_be_asked_for(newcomer, rows, sample):
    reply = newcomer.post("/api/onboarding/complete", {"study_mode": "balanced", "sample": sample}).get_json()
    assert reply["sample"]["seeded"] and reply["sample"]["rules"] == 0 and reply["sample"]["tasks"] == 10
    assert rows(newcomer.user_id)["fsrs_states"] == 0


# --------------------------------------------------------------------------- the student's own things
def test_clearing_takes_the_whole_semester_and_nothing_else(newcomer, rows, sql, seed):
    uid = newcomer.user_id
    own_rule = newcomer.post("/api/rules", {"lisp_code": OWN_RULE, "source_nl": "mine"}).get_json()["rule"]["id"]
    choose(newcomer)
    assert sql("SELECT id, lisp_code FROM symbolic_rules WHERE user_id = %s AND name = 'no-late-calculus'", uid) == [
        {"id": own_rule, "lisp_code": OWN_RULE}]                                          # a rule of that name was there first
    essay = newcomer.post("/planner/quick-add", {"title": "My own essay", "priority": 1, "estimated_minutes": 60,
                                                 "due_date": (datetime.now(TZ) + timedelta(days=2)).date().isoformat()}).get_json()["task"]["id"]
    sample_task = sql.scalar("SELECT id FROM planner_tasks WHERE user_id = %s AND title = 'English essay draft'", uid)
    newcomer.post(f"/api/intelligence/tasks/{essay}/dependencies", {"depends_on": [sample_task]})

    # Rebalance plans both kinds of tasks; the student also takes over a block Syllabix AI suggests for a sample task
    plan = newcomer.post("/api/intelligence/rebalance", {"time_budget_ms": 250}).get_json()
    applied = newcomer.post("/api/intelligence/rebalance/apply", {"proposal_id": plan["proposal_id"], "option": plan["best"]}).get_json()
    day = (datetime.now(TZ) + timedelta(days=9)).date().isoformat()
    chat = newcomer.post("/api/calendar/apply-schedule", {"blocks": [
        {"title": title, "date": day, "start_time": f"0{hour}:00", "end_time": f"0{hour}:45", "task_id": task_id}
        for hour, title, task_id in ((5, "Draft", sample_task), (6, "Mine", essay), (7, "No task", None))]})
    assert applied["success"] and chat.status_code == 201, (applied, chat.get_json())
    marks = sql("""SELECT DISTINCT t.is_sample AS task, e.is_sample AS block FROM events e
                     JOIN planner_tasks t ON t.id = e.planner_task_id WHERE e.user_id = %s ORDER BY 1""", uid)
    assert marks == [{"task": False, "block": False}, {"task": True, "block": True}]
    own_blocks = sql("SELECT id, title FROM events WHERE user_id = %s AND NOT is_sample ORDER BY id", uid)
    assert {re.sub(r" \(\d/\d\)$", "", b["title"]) for b in own_blocks} == {"Study: My own essay", "Mine", "No task"}

    cleared = newcomer.post("/api/onboarding/clear-sample", {}).get_json()
    assert cleared["success"] and cleared["rules"] == 2 and cleared["tasks"] >= 60
    assert rows(uid) == {"planner_tasks": 1, "events": len(own_blocks), "focus_sessions": 0, "symbolic_rules": 1,
                         "fsrs_states": 0, "task_dependencies": 0}
    assert sql("SELECT id, title FROM events WHERE user_id = %s ORDER BY id", uid) == own_blocks

    # taking back a plan whose sample blocks are gone is an answer, not a crash
    for revision in newcomer.get("/api/intelligence/revisions").get_json()["revisions"]:
        assert newcomer.get(f"/api/intelligence/revisions/{revision['id']}/check").status_code == 200
        assert newcomer.post(f"/api/intelligence/revisions/{revision['id']}/undo", {}).status_code in (200, 409)
    assert sql.scalar("SELECT COUNT(*) FROM events WHERE user_id = %s AND is_sample", uid) == 0
    assert newcomer.get("/api/risk/summary").status_code == 200 and newcomer.get("/api/analytics/summary").status_code == 200


def test_the_banner_stays_while_only_a_sample_rule_is_left(newcomer, sql):
    choose(newcomer)
    for table in ("planner_tasks", "events", "focus_sessions"):
        sql(f"DELETE FROM {table} WHERE user_id = %s AND is_sample", newcomer.user_id)
    banner = 'id="sampleBar"'
    assert banner in newcomer.raw.get("/dashboard").get_data(as_text=True)
    assert newcomer.post("/api/onboarding/clear-sample", {}).get_json()["rules"] == 3
    assert banner not in newcomer.raw.get("/dashboard").get_data(as_text=True)


def test_only_what_the_student_does_earns_badges_that_stay(newcomer):
    choose(newcomer)
    assert newcomer.get("/api/achievements").get_json()["unlocked"] >= 6                  # like the streak and the charts, from the sample
    assert newcomer.post("/api/rules", {"lisp_code": "(defrule mine :soft (task slot) 1)"}).status_code == 201
    calc = next(t["id"] for t in newcomer.get("/planner/view").get_json()["tasks"] if t["title"] == "AP Calculus mock exam")
    assert newcomer.post("/api/fsrs/review", {"task_id": calc, "rating": "good"}).status_code == 200      # practice on a sample
    assert newcomer.post("/api/onboarding/clear-sample", {}).status_code == 200
    badges = newcomer.get("/api/achievements").get_json()["badges"]
    assert [b["name"] for b in badges if b["unlocked"]] == ["Rule Architect"]
    assert next(b for b in badges if b["name"] == "Memory Keeper")["current"] == 0


def test_the_students_own_sessions_take_over_from_the_sample(newcomer, seed, sql, app):
    choose(newcomer)

    def learned():
        with app.test_request_context("/"):
            conn = db.get_db()
            profile = telemetry_engine.get_profile(conn, newcomer.user_id, tz=TZ)
            return len(profile.course), scheduling_data.focus_velocity(conn, newcomer.user_id)["samples"]
    task = seed.task(newcomer.user_id, "My own reading", subject="Philosophy", estimated_minutes=30, completed=1)
    own = {"task_id": task, "duration_minutes": 30, "started_at": "now", "completed_at": "now"}
    with_sample = learned()
    for n in range(1, telemetry_engine.MIN_ENERGY_SESSIONS + 1):
        assert learned()[0] >= with_sample[0] >= 5, n
        seed.focus_session(newcomer.user_id, **own)
    assert learned() == (1, 1)                                                            # only Philosophy counts from here on


def test_a_plan_for_a_sample_task_never_reaches_a_connected_calendar(newcomer, sql, monkeypatch):
    choose(newcomer)
    uid, pushes = newcomer.user_id, []
    monkeypatch.setattr(calendar_engine, "schedule_push", pushes.append)
    sql.insert("calendar_connections", user_id=uid, provider="google", can_write=True, is_default_target=True)
    newcomer.post("/planner/quick-add", {"title": "My own essay", "priority": 1, "estimated_minutes": 60,
                                         "due_date": (datetime.now(TZ) + timedelta(days=2)).date().isoformat()})
    plan = newcomer.post("/api/intelligence/rebalance", {"time_budget_ms": 250}).get_json()
    newcomer.post("/api/intelligence/rebalance/apply", {"proposal_id": plan["proposal_id"], "option": plan["best"]})
    assert sql("""SELECT DISTINCT is_sample, sync_status FROM events
                   WHERE user_id = %s AND planner_task_id IS NOT NULL AND is_deleted = 0 ORDER BY 1""", uid) == [
        {"is_sample": False, "sync_status": "pending"}, {"is_sample": True, "sync_status": "local"}]
    assert pushes == [uid]                                                                # for the student's own block


# --------------------------------------------------------------------------- flask seed-demo
@pytest.fixture
def seed_demo(app):
    def run(*args):
        result = app.test_cli_runner().invoke(args=["seed-demo", *args])
        return result.exit_code, result.output
    return run


def test_seed_demo_makes_an_account_a_reviewer_can_sign_in_to(seed_demo, app, anon, sql, rows):
    email = f"Reviewer-{uuid.uuid4().hex[:8]}@demo.test"
    code, output = seed_demo(email, "--mode", "daily_flow", "--timezone", "Europe/Berlin")
    assert code == 0 and "3 rules" in output
    user = sql.one("SELECT * FROM users WHERE email = %s", email.lower())
    assert (user["study_mode"], user["timezone"], user["onboarding_completed"], user["email_verified"]) == ("daily_flow", "Europe/Berlin", True, True)
    password = re.search(r"password (\S+)", output)[1]
    anon.get("/login")
    with anon.session_transaction() as s:
        token = s["csrf_token"]
    signed_in = anon.post("/login", data={"email": email, "password": password}, headers={"X-CSRF-Token": token})
    assert signed_in.status_code == 302 and "Research paper" in anon.get("/planner").get_data(as_text=True)

    before = rows(user["id"])
    code, output = seed_demo(email)                                                       # again: nothing changes
    assert code == 0 and "nothing changed" in output and password not in output and rows(user["id"]) == before
    first = sql.scalar("SELECT MIN(id) FROM planner_tasks WHERE user_id = %s", user["id"])
    code, output = seed_demo(email, "--fresh")                                            # a new semester around today
    assert code == 0 and "password" not in output and sql.scalar("SELECT MIN(id) FROM planner_tasks WHERE user_id = %s", user["id"]) > first
    assert sql.scalar("SELECT password_hash FROM users WHERE id = %s", user["id"]) == user["password_hash"]


def test_seed_demo_keeps_what_an_existing_account_has(seed_demo, make_user, seed, sql):
    user_id = make_user("Asia/Tokyo")
    mine = seed.task(user_id, "My own task")
    user = sql.one("SELECT * FROM users WHERE id = %s", user_id)
    code, output = seed_demo(user["email"], "--fresh", "--timezone", "Europe/Berlin")
    assert code == 0 and "password" not in output
    after = sql.one("SELECT * FROM users WHERE id = %s", user_id)
    assert {k for k in user if user[k] != after[k]} == {"has_sample_data", "study_mode"} and after["timezone"] == "Asia/Tokyo"
    assert sql.one("SELECT title, is_sample FROM planner_tasks WHERE id = %s", mine) == {"title": "My own task", "is_sample": False}


@pytest.mark.parametrize("args, complaint", [
    (("not-an-address",), "not an e-mail address"), (("a@b.test", "--timezone", "Mars/Base"), "not a known time zone"),
    (("a@b.test", "--mode", "lazy"), "'lazy' is not one of")])
def test_seed_demo_explains_wrong_input_and_does_nothing(seed_demo, sql, args, complaint, monkeypatch):
    monkeypatch.setattr(appmod.db, "init_db", lambda: pytest.fail("touched the database"))
    code, output = seed_demo(*args)
    assert code == 2 and complaint in output and "Traceback" not in output

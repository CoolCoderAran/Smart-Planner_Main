"""Analytics hub over HTTP + PostgreSQL: /api/analytics/summary (KPIs and deltas, ranges, course
filter, heatmap, calibration, energy, wins, empty account), Mastery badges unlocked from real
telemetry (every tier exactly at its threshold, persisted, sample rows ignored, the unlock toast
acknowledged once), CSV/JSON export, and the unchanged legacy /api/analytics."""
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, unquote

import pytest

import achievements as ach
import db

NOW = datetime.now(timezone.utc).replace(second=0, microsecond=0)


def utc(dt):
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def add_task(sql, uid, title, subject, est, days_ago=None, due_days=None, completed=False):
    done = NOW - timedelta(days=days_ago) if completed else None
    due = (NOW + timedelta(days=due_days)).date().isoformat() if due_days is not None else None
    return sql.insert("planner_tasks", user_id=uid, title=title, subject=subject, estimated_minutes=est, due_date=due,
                      due_time="23:59", completed=1 if completed else 0, completed_at=utc(done) if done else None)


def add_session(sql, uid, task, days_ago, minutes, hour=None, paused=0, pauses=0, sample=False, status="completed",
                calibrated=None):
    start = (NOW - timedelta(days=days_ago)).replace(hour=hour if hour is not None else 10, minute=0)
    if start > NOW:
        start = NOW - timedelta(hours=2)
    sql.insert("focus_sessions", user_id=uid, task_id=task, started_at=utc(start),
               completed_at=utc(start + timedelta(minutes=minutes + paused // 60)), duration_minutes=minutes, status=status,
               total_paused_seconds=paused, pause_count=pauses, is_sample=sample, calibrated_minutes=calibrated)


# --------------------------------------------------------------------------- brand-new account
def test_a_brand_new_account_gets_a_complete_empty_state(client):
    s = client.get("/api/analytics/summary").get_json()
    assert s["new_account"] and s["kpis"]["focus"]["minutes"] == 0 and s["kpis"]["focus"]["delta_pct"] is None
    assert s["kpis"]["on_time"]["rate"] is None
    assert s["heatmap"]["empty"] and len(s["heatmap"]["cells"]) == 84
    assert not s["energy"]["ready"] and s["calibration"]["empty"] and s["retention"]["empty"]
    assert s["wins"]["starter"] and len(s["wins"]["items"]) == 3
    assert not s["ahead"]["tasks"] and not s["ahead"]["undated"] and not any(d["planned_minutes"] for d in s["ahead"]["days"])
    days_left = 7 - (datetime.now(timezone.utc).weekday() + 1) % 7                    # of the week, which begins on Sunday
    assert s["goal"]["target_minutes"] == 120 * days_left and s["goal"]["percent"] == 0
    a = client.get("/api/achievements").get_json()
    assert a["unlocked"] == 0 and a["total"] == 12 and not a["new"] and a["next"]["id"] == "mastery_flow_master"


# --------------------------------------------------------------------------- aggregation
@pytest.fixture
def history(client, sql):
    uid = client.user_id
    calc = [add_task(sql, uid, f"Calc PS {i}", "Calc", 60, days_ago=i, due_days=-i + 1, completed=True) for i in range(1, 4)]
    bio = add_task(sql, uid, "Bio lab", "Biology", 45, days_ago=2, due_days=-4, completed=True)      # finished late
    for i, t in enumerate(calc):
        add_session(sql, uid, t, i + 1, 75, hour=9, calibrated=75)
    add_session(sql, uid, bio, 2, 50, hour=20, paused=600, pauses=2)
    add_session(sql, uid, calc[0], 9, 60, hour=9)                     # previous 7-day window
    add_session(sql, uid, None, 0, 30, hour=11)                       # general focus today
    add_session(sql, uid, None, 1, 300, sample=True)                  # onboarding sample row
    return client


def test_kpis_ranges_and_deltas(history):
    k = history.get("/api/analytics/summary?range=7d").get_json()["kpis"]
    assert k["focus"]["minutes"] == 75 * 3 + 50 + 30 + 300 and k["focus"]["previous_minutes"] == 60
    assert k["focus"]["delta_pct"] == round((605 - 60) / 60 * 100)
    assert k["streak"]["current"] >= 3 and k["streak"]["status"] in ("active", "pending")
    assert k["on_time"]["on_time"] == 3 and k["on_time"]["total"] == 4                  # the late Bio lab is the only miss
    assert k["accuracy"]["tasks"] == 4 and 70 <= k["accuracy"]["raw"] <= 90


def test_courses_calibration_energy_and_wins(history):
    s = history.get("/api/analytics/summary?range=7d").get_json()
    assert [x["key"] for x in s["courses"]][:2] == ["calc", "biology"]
    cal = {r["course"]: r for r in s["calibration"]["courses"]}
    assert cal["calc"]["estimate_minutes"] == 180 and cal["calc"]["actual_minutes"] == 225 + 60
    assert s["energy"]["peak"] and s["energy"]["peak"]["start"] <= 9 < s["energy"]["peak"]["end"]
    assert not s["wins"]["starter"] and any("best focus day" in w for w in s["wins"]["items"])


def test_minutes_on_a_step_of_a_step_count_for_the_project(client, sql):
    top = add_task(sql, client.user_id, "Project", "Art", 60, days_ago=1, completed=True)
    step = sql.insert("planner_tasks", user_id=client.user_id, title="Step", subject="Art", parent_id=top)
    detail = sql.insert("planner_tasks", user_id=client.user_id, title="Detail", subject="Art", parent_id=step)
    add_session(sql, client.user_id, detail, 1, 45)
    s = client.get("/api/analytics/summary?range=7d").get_json()
    assert [(c["course"], c["estimate_minutes"], c["actual_minutes"]) for c in s["calibration"]["courses"]] == [("art", 60, 45)]


def test_the_course_filter_applies_to_every_metric_but_the_streak_stays_global(history):
    k = history.get("/api/analytics/summary?range=7d").get_json()["kpis"]
    bio = history.get("/api/analytics/summary?range=7d&course=Biology").get_json()
    assert bio["course"] == "biology" and bio["kpis"]["focus"]["minutes"] == 50 and bio["kpis"]["on_time"]["total"] == 1
    assert [r["course"] for r in bio["calibration"]["courses"]] == ["biology"]
    assert bio["kpis"]["streak"]["current"] == k["streak"]["current"]


def test_memory_units_follow_the_course_filter_and_leave_with_the_task(history, sql):
    units = {}
    for title, subject in (("Bio vocab", "Biology"), ("Calc formulas", "Calc"), ("Bio lab terms", "Biology")):
        units[title] = add_task(sql, history.user_id, title, subject, 30)
        history.post("/api/fsrs/units", json={"task_id": units[title], "enabled": True})
    sql("UPDATE planner_tasks SET completed = 1 WHERE id = %s", units["Bio lab terms"])

    def shown(query=""):
        return {u["title"] for u in history.get("/api/analytics/summary" + query).get_json()["retention"]["units"]}
    assert shown() == {"Bio vocab", "Calc formulas"} and shown("?course=Biology") == {"Bio vocab"}


def test_all_time_term_and_unknown_inputs(history):
    allr = history.get("/api/analytics/summary?range=all").get_json()
    assert allr["range"]["key"] == "all" and allr["kpis"]["focus"]["delta_pct"] is None
    assert allr["kpis"]["focus"]["minutes"] == 665
    assert history.get("/api/analytics/summary?range=year&course=nope").get_json()["range"]["key"] == "7d"
    assert history.get("/api/analytics/summary?course=nope").get_json()["course"] is None
    assert history.get("/api/analytics/summary?range=term").get_json()["range"]["label"].startswith("This term")


# --------------------------------------------------------------------------- Mastery badges from real telemetry
def test_badges_unlock_from_telemetry_persist_and_the_toast_shows_once(history, sql, make_client):
    a = history.get("/api/achievements").get_json()
    by = {b["id"]: b for b in a["badges"]}
    assert by["mastery_deep_diver"]["unlocked"] and by["mastery_flow_master"]["unlocked"] and by["mastery_first_flame"]["unlocked"]
    assert by["mastery_calibrated_mind"]["current"] == 3 and by["mastery_calibrated_mind"]["progress_label"] == "3 / 5 sessions"
    assert a["stats"]["longest_session"] == 75                                         # the 300-minute sample row never counts
    assert {"mastery_deep_diver", "mastery_flow_master", "mastery_first_flame"} <= {b["id"] for b in a["new"]}
    rows = sql("SELECT achievement_id, seen_at FROM user_achievements WHERE user_id = %s AND achievement_id LIKE 'mastery%%'",
               history.user_id)
    assert len(rows) == a["unlocked"] and all(r["seen_at"] is None for r in rows)
    assert history.post("/api/achievements/seen", json={"ids": "x"}).status_code == 400
    assert history.post("/api/achievements/seen", json={"ids": [str(i) for i in range(13)]}).status_code == 400
    ids = [b["id"] for b in a["new"]]
    assert make_client().post("/api/achievements/seen", json={"ids": ids}).get_json()["marked"] == 0   # not theirs
    r = history.post("/api/achievements/seen", json={"ids": ids})
    assert r.status_code == 200 and r.get_json()["marked"] == len(ids)
    assert history.get("/api/achievements").get_json()["new"] == []


def test_early_and_late_are_early_and_late_where_the_student_lives(make_client, seed, sql):
    def earned(zone, started):
        c = make_client(zone)
        for day in (5, 12, 19):
            seed.focus_session(c.user_id, duration_minutes=25, started_at=f"2027-01-{day:02d} {started}", completed_at=f"2027-01-{day:02d} {started}", pause_count=1)
        c.post("/planner/toggle/%d" % seed.task(c.user_id, "Tick"))                       # any finished work evaluates the badges
        return {r["achievement_id"].removeprefix("mastery_") for r in sql("SELECT achievement_id FROM user_achievements WHERE user_id = %s", c.user_id)}
    assert earned("America/New_York", "12:59:00") == {"early_bird"} and earned("America/New_York", "13:00:00") == set()   # 7:59 and 8 AM
    assert earned("Asia/Kolkata", "16:30:00") == {"night_owl"} and earned("UTC", "16:30:00") == set()                     # 10 PM in India


def test_neuro_symbolic_badges_and_unlocks_that_survive_a_broken_streak(history, sql):
    uid = history.user_id
    history.get("/api/achievements")
    sql("INSERT INTO symbolic_rules (user_id, name, kind, lisp_code) VALUES (%s, 'no-late-calc', 'hard', "
        "'(defrule no-late-calc :hard (task slot) t)')", uid)
    sql("INSERT INTO rescue_proposals (user_id, payload, consumed_at) VALUES (%s, '{}'::jsonb, now())", uid)
    memo = add_task(sql, uid, "Spanish vocab", "Spanish", 30)
    sql("INSERT INTO fsrs_states (user_id, task_id, reps, stability, difficulty, last_reviewed_at, next_review_at) "
        "VALUES (%s, %s, 10, 5, 5, now(), now() + interval '5 days')", uid, memo)
    a2 = history.get("/api/achievements").get_json()
    by2 = {b["id"]: b for b in a2["badges"]}
    assert all(by2[x]["unlocked"] for x in ("mastery_rule_architect", "mastery_rescue_pilot", "mastery_memory_keeper"))
    assert {"mastery_rule_architect", "mastery_rescue_pilot", "mastery_memory_keeper"} <= {b["id"] for b in a2["new"]}
    sql("DELETE FROM focus_sessions WHERE user_id = %s", uid)
    a3 = history.get("/api/achievements").get_json()
    assert {b["id"] for b in a3["badges"] if b["unlocked"]} >= {"mastery_first_flame", "mastery_deep_diver"}
    ret = history.get("/api/analytics/summary").get_json()["retention"]
    assert ret["units"] and ret["units"][0]["title"] == "Spanish vocab" and ret["units"][0]["retention"] is not None
    assert ret["units"][0]["next_label"].startswith("in ")


def _seed_metric(sql, uid, metric, n):
    """Insert exactly ``n`` units of ``metric`` for a UTC student (each metric isolated)."""
    def session(day, hour, minutes=10, pauses=1, calibrated=None):
        start = (NOW - timedelta(days=day)).replace(hour=hour, minute=0)
        sql.insert("focus_sessions", user_id=uid, started_at=utc(start), completed_at=utc(start + timedelta(minutes=minutes)),
                   duration_minutes=minutes, status="completed", pause_count=pauses, calibrated_minutes=calibrated)
    if metric == "best_streak":
        for i in range(n):
            end = NOW - timedelta(days=i + 1)
            sql.insert("focus_sessions", user_id=uid, started_at=utc(end - timedelta(minutes=10)), completed_at=utc(end),
                       duration_minutes=10, status="completed", pause_count=1)
    elif metric == "longest_session":
        session(2, 13, minutes=n)
    elif metric in ("early_sessions", "night_sessions", "peak_sessions"):
        hour = {"early_sessions": 5, "night_sessions": 23, "peak_sessions": 10}[metric]
        for i in range(n):
            session(i + 1, hour)
    elif metric == "flow_sessions":
        for i in range(n):
            session(i + 1, 13, minutes=30, pauses=0)
    elif metric == "calibrated_sessions":
        for i in range(n):
            session(i + 1, 13, minutes=50, calibrated=50)
    elif metric == "rules_created":
        for i in range(n):
            sql("INSERT INTO symbolic_rules (user_id, name, kind, lisp_code) VALUES (%s, %s, 'soft', '(defrule r :soft (task) 0)')",
                uid, f"r{i}")
    elif metric == "rescues_applied":
        for _ in range(n):
            sql("INSERT INTO rescue_proposals (user_id, payload, consumed_at) VALUES (%s, '{}'::jsonb, now())", uid)
    elif metric == "reviews_done":
        task = sql.insert("planner_tasks", user_id=uid, title="Flashcards")
        sql("INSERT INTO fsrs_states (user_id, task_id, reps) VALUES (%s, %s, %s)", uid, task, n)
    else:
        raise AssertionError(metric)


@pytest.mark.parametrize("badge_id, metric, target", [(m[0], m[6], m[7]) for m in ach.MASTERY],
                         ids=[m[0] for m in ach.MASTERY])
def test_every_tier_unlocks_from_postgres_exactly_at_its_threshold(make_client, sql, badge_id, metric, target):
    short, enough = make_client(), make_client()
    _seed_metric(sql, short.user_id, metric, target - 1)
    _seed_metric(sql, enough.user_id, metric, target)
    below = {b["id"]: b for b in short.get("/api/achievements").get_json()["badges"]}[badge_id]
    at = {b["id"]: b for b in enough.get("/api/achievements").get_json()["badges"]}[badge_id]
    assert not below["unlocked"] and below["current"] == target - 1
    assert at["unlocked"] and at["new"]
    assert sql.scalar("SELECT COUNT(*) FROM user_achievements WHERE user_id = %s AND achievement_id = %s",
                      enough.user_id, badge_id) == 1


def test_finishing_a_65_minute_session_unlocks_deep_diver_right_away(client, sql):
    t = add_task(sql, client.user_id, "Essay", "History", 60)
    sid = client.post("/focus/start", json={"task_id": t, "planned_minutes": 90}).get_json()["session_id"]
    sql("UPDATE focus_sessions SET started_at = %s WHERE id = %s", utc(NOW - timedelta(minutes=65)), sid)
    client.post("/focus/complete", json={"session_id": sid})
    assert sql.one("SELECT 1 AS ok FROM user_achievements WHERE user_id = %s AND achievement_id = 'mastery_deep_diver'",
                   client.user_id) is not None


# --------------------------------------------------------------------------- export + legacy
def test_csv_and_json_export(history):
    r = history.raw.get("/api/analytics/export?format=csv&range=7d", headers={"X-Requested-With": "XMLHttpRequest"})
    lines = r.get_data(as_text=True).splitlines()
    assert r.status_code == 200 and r.mimetype == "text/csv" and lines[0] == "date,focus_minutes,sessions,tasks_completed"
    assert len(lines) == 8 and "attachment" in r.headers["Content-Disposition"]
    j = history.raw.get("/api/analytics/export?format=json&range=30d&course=calc",
                        headers={"X-Requested-With": "XMLHttpRequest"}).get_json()
    assert j["course"] == "calc" and len(j["daily"]) == 30 and "kpis" in j
    assert history.get("/api/analytics/export?format=xml").status_code == 400


def test_the_download_of_a_course_with_accents_has_a_header_every_server_can_send(client, sql):
    """HTTP headers are Latin-1 at best: the export of "Квантовая физика" was cut off by the web server."""
    add_task(sql, client.user_id, "Problem set", "Квантовая физика", 60, days_ago=1, completed=True)
    r = client.get("/api/analytics/export?format=csv&range=7d&course=" + quote("квантовая физика"))
    header = r.headers["Content-Disposition"]
    assert r.status_code == 200 and header.isascii() and header.startswith("attachment;")
    assert "квантовая-физика" in unquote(header)


def test_the_page_renders_the_hub(history, anon):
    page = history.raw.get("/analytics").get_data(as_text=True)
    assert all(f'id="{i}"' in page for i in ("anHub", "anHeat", "anEnergy", "anCal", "anGoalBar", "anBadgeGroups", "anWins",
                                            "anExportCsv"))
    xhr = {"X-Requested-With": "XMLHttpRequest"}
    assert anon.get("/api/analytics/summary", headers=xhr).status_code == 401
    assert anon.get("/api/achievements", headers=xhr).status_code == 401


def test_badge_definitions_that_were_rolled_back_are_written_again(app, sql, monkeypatch):
    """They used to count as stored right away, so after one failed request no badge could be unlocked."""
    badge, title = ach.MASTERY[0][:2]
    with app.app_context():
        conn = db.get_db()
        ach.sync_catalog(conn)
        conn.commit()
        sql("UPDATE achievements SET title = 'Old name' WHERE id = %s", badge)
        monkeypatch.setattr(ach, "_catalog_synced", False)              # a new version of the app starts
        ach.sync_catalog(conn)
        conn.rollback()
        ach.sync_catalog(conn)
        conn.commit()
    assert sql.scalar("SELECT title FROM achievements WHERE id = %s", badge) == title


def test_saving_the_profile_and_the_badges_takes_a_handful_of_statements(client, sql, statements):
    for n in range(12):
        task = add_task(sql, client.user_id, f"Problem set {n}", f"Course {n % 4}", 60, days_ago=n, completed=True)
        add_session(sql, client.user_id, task, n, 50)
    client.get("/api/achievements")                                 # writes the badge definitions once per process
    sql("DELETE FROM user_velocity_profiles WHERE user_id = %s", client.user_id)
    sql("DELETE FROM user_achievements WHERE user_id = %s", client.user_id)
    statements.clear()
    client.get("/api/analytics/summary")
    client.post("/planner/add", json={"title": "One more"})
    written = [s for s in statements if "INSERT INTO user_" in s]
    assert len(written) <= 4, written
    assert sql.scalar("SELECT COUNT(*) FROM user_energy_curves WHERE user_id = %s", client.user_id) == 24
    assert sql.scalar("SELECT COUNT(*) FROM user_velocity_profiles WHERE user_id = %s AND scope_type = 'course'", client.user_id) == 4
    assert sql.scalar("SELECT COUNT(*) FROM user_achievements WHERE user_id = %s", client.user_id) > 3


@pytest.mark.parametrize("ai, guest", [(True, False), (False, False), (True, True)])
def test_the_first_steps_only_lead_where_somebody_can_go(client, start_demo, monkeypatch, ai, guest):
    """No syllabus import without a language model, and no calendars for a guest."""
    monkeypatch.setattr("openai_client.is_configured", lambda: ai)
    page = (start_demo() if guest else client).raw.get("/analytics").get_data(as_text=True)
    assert ('href="/ai#syllabus"' in page, 'href="/calendar?calendars=1"' in page, 'class="an-step" href="/planner"' in page) == (ai, not guest, True)

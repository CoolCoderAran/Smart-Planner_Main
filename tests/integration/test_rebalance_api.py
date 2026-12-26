"""MCTS rebalance end to end (HTTP + PostgreSQL): preferences, hidden calendars, prerequisite
ordering, buffers around real events, minimal churn, stale plans (calendar change, hand-moved
block, plan in the past), two tabs applying at once, focus velocity, rate limiting + retention,
the search-budget clamp, and the Dashboard "Rebalance week" button's backend path."""
import os
import threading
from datetime import datetime, timedelta, timezone

import pytest

import db
import intelligence
import mcts_scheduler
import rebalance
import scheduling_data


def utc(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def soon(days):
    return (datetime.now(timezone.utc) + timedelta(days=days)).date().isoformat()


def test_rebalance_end_to_end_honours_hidden_calendars_prerequisites_buffers_and_churn(make_client, sql):
    c = make_client("America/New_York")
    now = datetime.now(timezone.utc)
    assert c.post("/api/intelligence/preferences", json={"work_start": "08:00", "work_end": "22:00", "buffer_minutes": 15,
                                                         "block_minutes": 60, "max_daily_minutes": 300,
                                                         "horizon_days": 5}).status_code == 200
    assert c.post("/api/intelligence/preferences", json={"buffer_minutes": 5}).status_code == 400
    a = c.post("/planner/add", json={"title": "Read", "estimated_minutes": 60, "due_date": soon(4)}).get_json()["task"]["id"]
    b = c.post("/planner/add", json={"title": "Write", "estimated_minutes": 120, "due_date": soon(4), "priority": 1}).get_json()["task"]["id"]
    c.post(f"/api/intelligence/tasks/{b}/dependencies", json={"depends_on": [a]})
    start = (now + timedelta(days=1)).replace(hour=15, minute=0, second=0, microsecond=0)
    user_event = sql.insert("events", user_id=c.user_id, title="Soccer practice", start_time=utc(start),
                            end_time=utc(start + timedelta(hours=2)), source="calendar")
    cal = sql.insert("calendar_connections", user_id=c.user_id, provider="ics", external_calendar_id="bdays",
                     display_name="Birthdays", is_visible=False)
    sql("""INSERT INTO events (user_id, title, start_time, end_time, is_all_day, source, connection_id, provider, external_id)
           VALUES (%s, 'Busy week (hidden)', %s, %s, 1, 'ics', %s, 'ics', 'hidden-1')""",
        c.user_id, (now - timedelta(days=1)).date().isoformat(), (now + timedelta(days=10)).date().isoformat(), cal)
    assert [x["is_hidden"] for x in c.get("/api/intelligence/calendars").get_json()["calendars"] if x["id"] == cal] == [True]

    r = c.post("/api/intelligence/rebalance", json={"time_budget_ms": 300})
    plan = r.get_json()
    rec = plan["options"][0]
    assert r.status_code == 200 and plan["proposal_id"] and plan["best"] == "recommended"
    assert plan["iterations"] > 0 and 0 <= plan["reward"] <= 1 and len(rec["day_metrics"]) == 5
    assert "blocks_fingerprint" not in plan and "blocks_since" not in plan            # internals not exposed
    assert max(x["end"] for x in rec["blocks"] if x["task_id"] == a) <= min(x["start"] for x in rec["blocks"] if x["task_id"] == b)

    applied = c.post("/api/intelligence/rebalance/apply", json={"proposal_id": plan["proposal_id"]}).get_json()
    assert applied["created"] == len(rec["blocks"]) and applied["revision_id"]
    blocks = sql("SELECT start_time, end_time FROM events WHERE user_id = %s AND source = 'ai' AND is_deleted = 0", c.user_id)
    assert sql.one("SELECT title, start_time, is_deleted FROM events WHERE id = %s", user_event) == {
        "title": "Soccer practice", "start_time": utc(start), "is_deleted": 0}
    assert all(x["end_time"] <= utc(start - timedelta(minutes=15)) or x["start_time"] >= utc(start + timedelta(hours=2, minutes=15))
               for x in blocks)
    m = sql("SELECT mcts_iterations, reward_score FROM ai_request_metrics WHERE user_id = %s AND endpoint = 'rebalance'", c.user_id)
    assert m and m[0]["mcts_iterations"] == plan["iterations"] and m[0]["reward_score"] is not None

    r2 = c.post("/api/intelligence/rebalance", json={"time_budget_ms": 300}).get_json()
    applied2 = c.post("/api/intelligence/rebalance/apply", json={"proposal_id": r2["proposal_id"]}).get_json()
    assert applied2.get("kept", 0) >= 1                                               # minimal churn
    chk = c.get(f"/api/intelligence/revisions/{applied['revision_id']}/check").get_json()
    assert len(chk["conflicts"]) == applied2.get("moved", 0) + applied2.get("removed", 0)


def test_a_deadline_without_a_length_is_no_collision(client, sql):
    """Canvas and others put a due time into their feeds as an event that ends when it starts. The scheduler rightly plans
    over it, and then the plan could never be saved: "Your calendar changed", however often it was made again."""
    client.post("/planner/add", json={"title": "Essay", "estimated_minutes": 60, "due_date": soon(3)})
    first = client.post("/api/intelligence/rebalance", json={"time_budget_ms": 250}).get_json()["options"][0]["blocks"][0]
    middle = utc(datetime.fromisoformat(first["start"]) + timedelta(minutes=20))
    sql.insert("events", user_id=client.user_id, title="Homework due", start_time=middle, end_time=middle, source="ics")
    plan = client.post("/api/intelligence/rebalance", json={"time_budget_ms": 250}).get_json()
    assert plan["options"][0]["blocks"][0]["start"] == first["start"]
    r = client.post("/api/intelligence/rebalance/apply", json={"proposal_id": plan["proposal_id"]})
    assert r.status_code == 200 and r.get_json()["created"] == len(plan["options"][0]["blocks"])


def test_a_new_busy_event_makes_the_plan_stale(client, sql):
    client.post("/planner/add", json={"title": "Essay", "estimated_minutes": 60, "due_date": soon(3)})
    plan = client.post("/api/intelligence/rebalance", json={"time_budget_ms": 250}).get_json()
    blk = plan["options"][0]["blocks"][0]
    sql.insert("events", user_id=client.user_id, title="Dentist", start_time=blk["start_utc"], end_time=blk["end_utc"],
               source="calendar")
    r = client.post("/api/intelligence/rebalance/apply", json={"proposal_id": plan["proposal_id"]})
    assert r.status_code == 409 and r.get_json()["code"] == "PLAN_STALE"


def test_a_block_moved_by_hand_after_the_preview_makes_the_plan_stale_and_stays_put(client, sql):
    client.post("/planner/add", json={"title": "Essay", "estimated_minutes": 120, "due_date": soon(5)})
    first = client.post("/api/intelligence/rebalance", json={"time_budget_ms": 250}).get_json()
    client.post("/api/intelligence/rebalance/apply", json={"proposal_id": first["proposal_id"]})
    plan = client.post("/api/intelligence/rebalance", json={"time_budget_ms": 250}).get_json()
    mine = sql.one("SELECT id FROM events WHERE user_id = %s AND source = 'ai' AND is_deleted = 0 ORDER BY id LIMIT 1",
                   client.user_id)["id"]
    sql("UPDATE events SET start_time = %s, end_time = %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s",
        "2031-06-01 20:00:00", "2031-06-01 21:00:00", mine)                              # the student drags a block
    r = client.post("/api/intelligence/rebalance/apply", json={"proposal_id": plan["proposal_id"]})
    assert r.status_code == 409 and r.get_json()["code"] == "PLAN_STALE"
    assert sql.scalar("SELECT start_time FROM events WHERE id = %s", mine) == "2031-06-01 20:00:00"
    assert sql.scalar("SELECT consumed_at FROM ai_proposals WHERE id = %s", plan["proposal_id"]) is None   # retryable


def test_a_block_dragged_while_the_plan_is_being_made_makes_it_stale_and_stays_put(client, sql, monkeypatch):
    """The optimizer takes up to two seconds, and there may be a second tab."""
    client.post("/planner/add", json={"title": "Essay", "estimated_minutes": 120, "due_date": soon(5)})
    first = client.post("/api/intelligence/rebalance", json={"time_budget_ms": 250}).get_json()
    client.post("/api/intelligence/rebalance/apply", json={"proposal_id": first["proposal_id"]})
    mine = sql.scalar("SELECT id FROM events WHERE user_id = %s AND source = 'ai' AND is_deleted = 0 ORDER BY id LIMIT 1", client.user_id)
    real = mcts_scheduler.optimize

    def optimize(*args, **kw):
        plan = real(*args, **kw)
        sql("UPDATE events SET start_time = '2031-06-01 20:00:00', end_time = '2031-06-01 21:00:00' WHERE id = %s", mine)
        return plan
    monkeypatch.setattr(mcts_scheduler, "optimize", optimize)
    plan = client.post("/api/intelligence/rebalance", json={"time_budget_ms": 250}).get_json()
    r = client.post("/api/intelligence/rebalance/apply", json={"proposal_id": plan["proposal_id"]})
    assert (r.status_code, r.get_json()["code"]) == (409, "PLAN_STALE")
    assert sql.scalar("SELECT start_time FROM events WHERE id = %s", mine) == "2031-06-01 20:00:00"


def test_a_task_finished_after_the_preview_makes_the_plan_stale(client, sql):
    tasks = [client.post("/planner/add", json={"title": t, "estimated_minutes": 30}).get_json()["task"]["id"] for t in ("Essay", "Lab")]
    plan = client.post("/api/intelligence/rebalance", json={"time_budget_ms": 250}).get_json()
    client.post(f"/planner/toggle/{tasks[0]}")
    r = client.post("/api/intelligence/rebalance/apply", json={"proposal_id": plan["proposal_id"]})
    assert (r.status_code, r.get_json()["code"], r.get_json()["details"]) == (409, "PLAN_STALE", [tasks[0]])
    assert sql.scalar("SELECT COUNT(*) FROM events WHERE user_id = %s", client.user_id) == 0


def test_a_plan_whose_blocks_already_started_is_stale(make_user, seed, app):
    uid = make_user()
    tid = seed.task(uid, "Old plan")
    old = {"label": "Recommended", "blocks": [{"task_id": tid, "title": "Old plan", "chunk_index": 1, "chunk_count": 1,
           "start": "2026-01-01T10:00:00+00:00", "end": "2026-01-01T11:00:00+00:00",
           "start_utc": "2026-01-01 10:00:00", "end_utc": "2026-01-01 11:00:00"}]}
    with app.app_context():
        conn = db.get_db()
        try:
            rebalance.apply_option(conn, uid, old)
            stale = None
        except rebalance.StalePlanError as exc:
            stale = str(exc)
        conn.rollback()
    assert stale and "past" in stale


def test_two_tabs_applying_two_plans_at_once_one_wins_and_no_duplicates(client, sql):
    client.post("/planner/add", json={"title": "Project", "estimated_minutes": 180, "due_date": soon(6)})
    p1 = client.post("/api/intelligence/rebalance", json={"time_budget_ms": 250}).get_json()
    p2 = client.post("/api/intelligence/rebalance", json={"time_budget_ms": 250}).get_json()
    results = {}

    def apply(name, pid):
        results[name] = client.other_device().post("/api/intelligence/rebalance/apply", json={"proposal_id": pid})
    threads = [threading.Thread(target=apply, args=(n, p["proposal_id"])) for n, p in (("one", p1), ("two", p2))]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(r.status_code for r in results.values()) == [200, 409]
    live = sql.scalar("SELECT COUNT(*) FROM events WHERE user_id = %s AND source = 'ai' AND is_deleted = 0", client.user_id)
    winner = next(r for r in results.values() if r.status_code == 200).get_json()
    assert live == winner["created"]


def test_the_same_proposal_cannot_be_applied_twice(client):
    client.post("/planner/add", json={"title": "Essay", "estimated_minutes": 60, "due_date": soon(3)})
    plan = client.post("/api/intelligence/rebalance", json={"time_budget_ms": 250}).get_json()
    assert client.post("/api/intelligence/rebalance/apply", json={"proposal_id": plan["proposal_id"]}).status_code == 200
    again = client.post("/api/intelligence/rebalance/apply", json={"proposal_id": plan["proposal_id"]})
    assert again.status_code == 409 and again.get_json()["code"] == "PROPOSAL_CONSUMED"


def test_focus_velocity_scales_the_remaining_work(client, sql):
    done = client.post("/planner/add", json={"title": "Old task", "estimated_minutes": 60}).get_json()["task"]["id"]
    client.post(f"/planner/toggle/{done}", json={})
    for _ in range(3):
        sql("""INSERT INTO focus_sessions (user_id, task_id, started_at, completed_at, duration_minutes, status)
               VALUES (%s, %s, %s, %s, 60, 'completed')""", client.user_id, done, "2099-01-01T10:00:00Z",
            datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    velocity = client.get("/api/intelligence/preferences").get_json()["velocity"]
    assert velocity["samples"] == 1 and velocity["ratio"] > 1.0                         # 180 actual vs 60 estimated, shrunk
    client.post("/planner/add", json={"title": "New task", "estimated_minutes": 100, "due_date": soon(6)})
    plan = client.post("/api/intelligence/rebalance", json={"time_budget_ms": 250}).get_json()
    assert sum(x["minutes"] for x in plan["options"][0]["blocks"]) >= round(100 * velocity["ratio"]) - 5


def test_no_open_tasks_is_a_friendly_empty_plan(client):
    r = client.post("/api/intelligence/rebalance", json={})
    assert r.status_code == 200 and r.get_json()["empty"] is True and r.get_json()["message"]


def test_rebalance_is_rate_limited_and_old_previews_are_pruned(client, sql, quota_used):
    client.post("/planner/add", json={"title": "Essay", "estimated_minutes": 60, "due_date": soon(3)})
    quota_used(client.user_id, "rebalances", intelligence.REBALANCE_PER_MINUTE)
    r = client.post("/api/intelligence/rebalance", json={"time_budget_ms": 250})
    assert r.status_code == 429 and r.get_json()["code"] == "RATE_LIMITED"
    sql("DELETE FROM auth_throttle")
    sql("""INSERT INTO ai_proposals (user_id, kind, payload, created_at)
           SELECT %s, 'rebalance', '{}'::jsonb, now() - interval '3 days' FROM generate_series(1, 5)""", client.user_id)
    r = client.post("/api/intelligence/rebalance", json={"time_budget_ms": 250})
    assert r.status_code == 200
    assert sql.scalar("SELECT COUNT(*) FROM ai_proposals WHERE user_id = %s", client.user_id) == 1


def test_a_prerequisite_is_planned_even_if_the_list_is_too_long_for_it(make_user, seed, sql, app):
    """Only the most urgent tasks are planned at once. Without what has to come first, their order would be wrong."""
    uid = make_user()
    late, later, gone = (seed.task(uid, title, due_date="2030-12-31") for title in ("Read the book", "Buy the book", "Old outline"))
    urgent = [seed.task(uid, f"Essay {n}", due_date="2030-01-05") for n in range(scheduling_data.MAX_TASKS)]
    seed.task(uid, "Not urgent", due_date="2030-06-01")
    for task, needed in ((urgent[0], late), (urgent[0], gone), (late, later)):
        sql("INSERT INTO task_dependencies (user_id, task_id, depends_on_task_id) VALUES (%s, %s, %s)", uid, task, needed)
    sql("UPDATE planner_tasks SET is_deleted = 1 WHERE id = %s", gone)
    with app.app_context():
        tasks = scheduling_data.load_inputs(db.get_db(), uid)[0]
    assert {t.id for t in tasks} == {*urgent, late, later} and next(t for t in tasks if t.id == urgent[0]).depends_on == (late,)


def test_the_dice_are_the_same_for_a_whole_day(same_dice, make_user, app):
    """Whoever presses Rebalance twice gets the same plan twice."""
    ada, ben, morning = make_user(), make_user(), datetime(2027, 1, 4, 9, tzinfo=timezone.utc)
    with app.app_context():
        def dice(user, when):
            return same_dice(db.get_db(), user, now=when)[3].seed
        assert dice(ada, morning) == dice(ada, morning + timedelta(hours=9))
        assert len({dice(ada, morning), dice(ada, morning + timedelta(days=1)), dice(ben, morning)}) == 3


def test_an_event_that_nobody_can_read_does_not_stop_the_planning(client, seed):
    client.post("/planner/add", json={"title": "Essay", "estimated_minutes": 60, "due_date": soon(3)})
    seed.event(client.user_id, "Odd", f"{soon(1)} soon", f"{soon(1)} later", source="calendar")
    r = client.post("/api/intelligence/rebalance", json={"time_budget_ms": 250})
    assert r.status_code == 200 and len(r.get_json()["options"][0]["blocks"]) == 1


def test_load_inputs_clamps_the_search_budget(make_user, app):
    uid = make_user()
    with app.app_context():
        conn = db.get_db()
        *_x, big, _m = scheduling_data.load_inputs(conn, uid, overrides={"iterations": 100000, "time_budget_ms": 9000})
        *_x, small, _m = scheduling_data.load_inputs(conn, uid, overrides={"iterations": 3, "time_budget_ms": 5})
        *_x, default, _m = scheduling_data.load_inputs(conn, uid)
    assert (big.iterations, big.time_budget_ms) == (2000, 500)
    assert (small.iterations, small.time_budget_ms) == (500, 250)
    assert 500 <= default.iterations <= 2000 and 250 <= default.time_budget_ms <= 500 and default.buffer_minutes == 15


# --------------------------------------------------------------------------- the Dashboard button's backend path
def test_rebalance_week_button_preview_apply_and_refreshed_dashboard(client, seed, sql):
    html = client.get("/dashboard").get_data(as_text=True)
    assert 'id="rebalanceBtn"' in html and 'id="schedule"' in html and 'class="section-head"' in html
    js = open(os.path.join(os.path.dirname(__file__), "..", "..", "static", "dashboard.js"), encoding="utf-8").read()
    assert '"/api/intelligence/rebalance"' in js and '"/api/intelligence/rebalance/apply"' in js and "coming soon" not in js
    seed.task(client.user_id, "Essay draft", due_date=soon(4), estimated_minutes=120, priority=1)
    body = client.post("/api/intelligence/rebalance", json={"horizon_days": 7}).get_json()
    assert body.get("proposal_id") and body.get("best")
    res = client.post("/api/intelligence/rebalance/apply", json={"proposal_id": body["proposal_id"], "option": body["best"]}).get_json()
    assert res["success"] and res["created"] >= 1 and "summary" in res
    blocks = sql("SELECT title FROM events WHERE user_id = %s AND is_deleted = 0 AND source <> 'calendar'", client.user_id)
    assert any("Essay draft" in b["title"] for b in blocks)
    fresh = client.get("/dashboard")
    assert fresh.status_code == 200 and 'id="schedule"' in fresh.get_data(as_text=True)
    again = client.post("/api/intelligence/rebalance/apply", json={"proposal_id": body["proposal_id"], "option": body["best"]})
    assert again.status_code == 409 and again.get_json()["code"] == "PROPOSAL_CONSUMED"     # a double-click can't apply twice


@pytest.mark.parametrize("moment", ["before_the_write", "during_the_calendar_check"])
def test_a_drag_that_lands_mid_apply_is_never_overwritten(client, sql, monkeypatch, moment):
    """Deterministic version of the race in test_revisions.py: the student's drag commits while an
    apply is in flight, either right before the AI writes that block or between the fingerprint
    check and the read the writes are based on. Regression: the AI used to overwrite the drag
    silently; now the writes are compare-and-set against the snapshot the fingerprint checked."""
    import rebalance
    import revisions
    task_id = client.post("/planner/add", json={"title": "Project", "estimated_minutes": 180,
                                                "due_date": soon(6)}).get_json()["task"]["id"]
    first = client.post("/api/intelligence/rebalance", json={"time_budget_ms": 250}).get_json()
    client.post("/api/intelligence/rebalance/apply", json={"proposal_id": first["proposal_id"]})
    # less work left: the next plan has to remove surplus blocks (the guarded write path)
    client.post(f"/planner/update/{task_id}", json={"title": "Project", "estimated_minutes": 50, "due_date": soon(6)})
    second = client.post("/api/intelligence/rebalance", json={"time_budget_ms": 250}).get_json()
    blocks = [b["id"] for b in sql("SELECT id FROM events WHERE user_id = %s AND source = 'ai' AND is_deleted = 0 "
                                   "ORDER BY start_time", client.user_id)]
    surplus, dragged = blocks[-1], []                                                # a block the new plan drops

    def drag():
        dragged.append(surplus)
        sql("UPDATE events SET title = 'Moved by me', start_time = '2031-06-01 20:00:00', end_time = '2031-06-01 21:00:00', "
            "updated_at = CURRENT_TIMESTAMP WHERE id = %s", surplus)                  # commits on its own connection

    if moment == "before_the_write":
        original = revisions.RevisionRecorder.capture

        def capture(self, entity_type, entity_ids):
            found = original(self, entity_type, entity_ids)
            if entity_type == "event" and not dragged:
                drag()
            return found
        monkeypatch.setattr(revisions.RevisionRecorder, "capture", capture)
    else:
        original = rebalance._busy_now

        def busy_now(*args, **kwargs):
            if not dragged:
                drag()
            return original(*args, **kwargs)
        monkeypatch.setattr(rebalance, "_busy_now", busy_now)
    r = client.post("/api/intelligence/rebalance/apply", json={"proposal_id": second["proposal_id"]})
    assert dragged, "the apply reached the injection point"
    assert r.status_code == 409 and r.get_json()["code"] == "PLAN_STALE"
    assert sql.one("SELECT title, start_time, is_deleted FROM events WHERE id = %s", surplus) == {
        "title": "Moved by me", "start_time": "2031-06-01 20:00:00", "is_deleted": 0}


def test_applying_undoing_and_restoring_take_the_same_few_queries_for_any_size(client, app, sql, seed, statements):
    """Regression: a plan of 88 blocks took 903 queries, its undo 1,076 and restoring it 1,132."""
    def at(hours):
        return utc(datetime(2031, 3, 3, tzinfo=timezone.utc) + timedelta(hours=hours))

    def calendar():
        return sql("SELECT planner_task_id, start_time FROM events WHERE user_id = %s AND is_deleted = 0 ORDER BY 1, 2", client.user_id)

    queries = []
    for third in (1, 12):                                       # a third is moved, a third removed, a third is new
        sql("UPDATE events SET is_deleted = 1 WHERE user_id = %s", client.user_id)
        tasks = [seed.task(client.user_id, f"Task {n}") for n in range(3 * third)]
        for n, task in enumerate(tasks[:2 * third]):
            seed.event(client.user_id, "Study", at(n), at(n + 1), source="ai", planner_task_id=task)
        before = calendar()
        plan = [{"task_id": task, "title": "Study", "start_utc": at(100 + n), "end_utc": at(101 + n),
                 "start": at(100 + n) + "+00:00", "end": at(101 + n) + "+00:00"}
                for n, task in enumerate(tasks[:third] + tasks[2 * third:])]
        statements.clear()
        with app.app_context():
            done = rebalance.apply_option(db.get_db(), client.user_id, {"blocks": plan})
            db.get_db().commit()
        used, after = [len(statements)], calendar()
        assert (done["moved"], done["removed"], done["created"], len(after)) == (third, third, third, 2 * third)
        for step, expected in (("undo", before), ("restore", after)):
            statements.clear()
            r = client.post(f"/api/intelligence/revisions/{done['revision_id']}/{step}", json={})
            used.append(len(statements))
            assert r.get_json()["changed"] == 3 * third and calendar() == expected
        queries.append(used)
    assert queries[0] == queries[1]


# --------------------------------------------------------------------------- preferences the optimizer can always work with
@pytest.mark.parametrize("bad, message", [
    ({"work_start": "8am"}, "work_start must be HH:MM"), ({"work_end": "24:00"}, "work_end must be HH:MM"),
    ({"work_start": "09:00", "work_end": "09:20"}, "at least 30 minutes"), ({"work_start": "22:00", "work_end": "06:00"}, "at least 30 minutes"),
    ({"peak_start": "15:00", "peak_end": "14:00"}, "Peak end must be after"), ({"work_days": []}, "at least one working day"),
    ({"work_days": [0, 7]}, "at least one working day"), ({"work_days": "mon,tue"}, "weekday numbers"),
    ({"horizon_days": 0}, "between 1 and 60"), ({"horizon_days": 9999}, "between 1 and 60"), ({"max_daily_minutes": 5}, "between 30 and 960"),
    ({"block_minutes": "long"}, "whole number"), ({"semester_start_date": "2026-02-30"}, "YYYY-MM-DD"),
    ({"semester_start_date": "9999-12-31"}, "YYYY-MM-DD"),
])
def test_preferences_that_would_break_the_optimizer_are_refused_and_nothing_changes(client, bad, message):
    good = {"work_start": "08:00", "work_end": "20:00", "work_days": "0,2,4", "horizon_days": 10, "semester_start_date": "2026-01-12"}
    before = client.post("/api/intelligence/preferences", json=good).get_json()["preferences"]
    assert good.items() <= before.items()
    r = client.post("/api/intelligence/preferences", json={"max_daily_minutes": 300, **bad})
    assert r.status_code == 400 and message in r.get_json()["error"]
    assert client.get("/api/intelligence/preferences").get_json()["preferences"] == before
    cleared = client.post("/api/intelligence/preferences", json={"semester_start_date": "", "work_days": [6, 5]}).get_json()["preferences"]
    assert cleared["semester_start_date"] is None and cleared["work_days"] == "5,6"

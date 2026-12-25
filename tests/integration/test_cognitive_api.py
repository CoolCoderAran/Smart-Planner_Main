"""Cognitive Engine over HTTP + PostgreSQL: the telemetry profile (per-course multipliers, outlier
resistance, energy curve persisted) feeding the optimizer and the one-click override; FSRS memory
units, reviews, review blocks injected into rebalance and the focus-completion prompt; the cached
risk forecast; and Rescue My Week (three Pareto plans, prerequisite-safe, applied atomically
through the revision log, undoable, stale-safe, private, rate-limited)."""
import re
from datetime import datetime, timedelta, timezone

import pytest

import cognitive_api
import crisis_recovery
import revisions

NOW = datetime.now(timezone.utc)


def utc(dt):
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def soon(days):
    return (NOW + timedelta(days=days)).date().isoformat()


def finished_task(sql, uid, title, subject, est, actual, days_ago=2, hour=10, status="completed", paused=0):
    tid = sql.insert("planner_tasks", user_id=uid, title=title, subject=subject, estimated_minutes=est, completed=1,
                     completed_at=utc(NOW))
    start = (NOW - timedelta(days=days_ago)).replace(hour=hour, minute=0, second=0, microsecond=0)
    sql.insert("focus_sessions", user_id=uid, task_id=tid, started_at=utc(start),
               completed_at=utc(start + timedelta(minutes=actual + paused)), duration_minutes=actual, status=status,
               total_paused_seconds=paused * 60)
    return tid


# --------------------------------------------------------------------------- telemetry
@pytest.fixture
def calibrated(client, sql):
    for i in range(6):
        finished_task(sql, client.user_id, f"Calc PS {i}", "Calc", 60, 90, days_ago=i + 1, hour=9)
    for i in range(4):
        finished_task(sql, client.user_id, f"History reading {i}", "History", 60, 48, days_ago=i + 1, hour=15)
    finished_task(sql, client.user_id, "Forgot the timer", "Calc", 30, 600, days_ago=1, hour=22)        # outlier
    client.open_calc = client.post("/planner/add", json={"title": "Calc PS 7", "subject": "Calc", "estimated_minutes": 60,
                                                         "due_date": soon(5)}).get_json()["task"]["id"]
    return client


def test_the_profile_learns_per_course_multipliers_and_resists_an_outlier(calibrated, sql):
    prof = calibrated.get("/api/telemetry/profile").get_json()
    courses = {x["course"]: x for x in prof["courses"]}
    assert courses["calc"]["multiplier"] > 1.2 > 1.0 > courses["history"]["multiplier"]
    assert courses["calc"]["multiplier"] < 1.7                           # one forgotten 10-hour timer doesn't wreck it
    cal = next(x for x in prof["calibrations"] if x["task_id"] == calibrated.open_calc)
    assert cal["basis"] == "course" and cal["minutes"] > 70
    assert re.fullmatch(r"You usually need 1 h \d+ min for this, not 1 h \(\d+ focus sessions in Calc\)\.", cal["text"]), cal["text"]
    assert len(prof["energy_curve"]) == 24 and prof["energy_curve"][9]["samples"] >= 6
    scopes = {(r["scope_type"], r["scope_key"]) for r in
              sql("SELECT scope_type, scope_key FROM user_velocity_profiles WHERE user_id = %s", calibrated.user_id)}
    assert {("global", "*"), ("course", "calc"), ("course", "history")} <= scopes
    assert sql.scalar("SELECT COUNT(*) FROM user_energy_curves WHERE user_id = %s", calibrated.user_id) == 24


def test_rebalance_plans_the_calibrated_duration_until_the_student_overrides_it(calibrated, make_client):
    cal = next(x for x in calibrated.get("/api/telemetry/profile").get_json()["calibrations"]
               if x["task_id"] == calibrated.open_calc)
    plan = calibrated.post("/api/intelligence/rebalance", json={"time_budget_ms": 250}).get_json()
    planned = sum(b["minutes"] for b in plan["options"][0]["blocks"] if b["task_id"] == calibrated.open_calc)
    assert planned >= cal["minutes"] - 5
    r = calibrated.post("/api/telemetry/override", json={"task_id": calibrated.open_calc, "use_my_estimate": True})
    assert r.status_code == 200 and r.get_json()["calibration"]["opt_out"] is True
    assert r.get_json()["calibration"]["applied_minutes"] == 60
    plan = calibrated.post("/api/intelligence/rebalance", json={"time_budget_ms": 250}).get_json()
    planned = sum(b["minutes"] for b in plan["options"][0]["blocks"] if b["task_id"] == calibrated.open_calc)
    assert 55 <= planned <= 65
    details = calibrated.get(f"/planner/task/{calibrated.open_calc}/details").get_json()
    assert details["calibration"]["opt_out"] is True and details["memory"]["enabled"] is False
    assert make_client().post("/api/telemetry/override", json={"task_id": calibrated.open_calc}).status_code == 404


# --------------------------------------------------------------------------- FSRS memory units
@pytest.fixture
def bio(client):
    client.bio = client.post("/planner/add", json={"title": "Bio midterm", "subject": "Biology", "estimated_minutes": 60,
                                                   "due_date": soon(12)}).get_json()["task"]["id"]
    return client


def test_memory_units_reviews_and_review_blocks(bio, sql):
    d = bio.get(f"/planner/task/{bio.bio}/details").get_json()
    assert d["memory"]["suggested"] is True and d["memory"]["enabled"] is False          # exam-looking task
    r = bio.post("/api/fsrs/units", json={"task_id": bio.bio, "enabled": True})
    assert r.status_code == 200 and r.get_json()["unit"]["due"] is True
    r = bio.post("/api/fsrs/review", json={"task_id": bio.bio, "rating": "good"})
    unit = r.get_json()["unit"]
    assert r.status_code == 200 and 3.5 < unit["interval_days"] < 3.9 and unit["reps"] == 1
    assert "Next review in" in r.get_json()["message"]
    nxt = datetime.fromisoformat(unit["next_review_at"])
    plan = bio.post("/api/intelligence/rebalance", json={"time_budget_ms": 250}).get_json()
    reviews = [b for b in plan["options"][0]["blocks"] if b.get("kind") == "review"]
    assert plan["reviews"] == 1 and len(reviews) == 1
    assert reviews[0]["task_id"] == bio.bio and reviews[0]["title"] == "Review: Bio midterm"
    start = datetime.fromisoformat(reviews[0]["start"]).astimezone(timezone.utc)
    assert nxt - timedelta(days=1.5) <= start <= nxt                                    # just before R drops below 90%
    r = bio.post("/api/intelligence/rebalance/apply", json={"proposal_id": plan["proposal_id"], "option": plan["best"]})
    assert r.status_code == 200
    assert sql.scalar("SELECT COUNT(*) FROM events WHERE user_id = %s AND title = 'Review: Bio midterm' AND is_deleted = 0",
                      bio.user_id) == 1
    again = bio.post("/api/fsrs/review", json={"task_id": bio.bio, "rating": "again"}).get_json()["unit"]
    assert again["interval_days"] < unit["interval_days"] and again["lapses"] == 1
    units = bio.get("/api/fsrs/units").get_json()["units"]
    assert units[0]["task_id"] == bio.bio and units[0]["retrievability"] is not None


@pytest.mark.parametrize("rating", ["meh", "", None, 5, 0, "goodd"])
def test_bad_ratings_are_400(bio, rating):
    bio.post("/api/fsrs/units", json={"task_id": bio.bio, "enabled": True})
    assert bio.post("/api/fsrs/review", json={"task_id": bio.bio, "rating": rating}).status_code == 400


@pytest.mark.parametrize("retention, status", [("a lot", 400), (None, 400), ([0.9], 400), ("nan", 400), (0.69, 400), (1, 400), (0.7, 200), ("0.99", 200)])
def test_the_share_a_student_wants_to_remember(bio, sql, retention, status):
    r = bio.post("/api/fsrs/units", json={"task_id": bio.bio, "desired_retention": retention})
    assert r.status_code == status and (status == 200 or r.get_json()["code"] == "VALIDATION_ERROR")
    stored = sql.scalar("SELECT desired_retention FROM fsrs_states WHERE task_id = %s", bio.bio)
    assert stored == (pytest.approx(float(retention)) if status == 200 else None)


def test_nothing_is_reviewed_once_the_exam_is_over_or_the_task_is_done(bio, sql):
    def add(title, **fields):
        task = bio.post("/planner/add", json={"title": title, "estimated_minutes": 30, **fields}).get_json()["task"]["id"]
        bio.post("/api/fsrs/units", json={"task_id": task, "enabled": True})
        return task
    ahead, _over, done = add("Chem final", due_date=soon(9)), add("Physics final", due_date=soon(-1)), add("Spanish vocab")
    sql("UPDATE planner_tasks SET completed = 1 WHERE id = %s", done)
    plan = bio.post("/api/intelligence/rebalance", json={"time_budget_ms": 250}).get_json()
    assert [b["task_id"] for b in plan["options"][0]["blocks"] if b.get("kind") == "review"] == [ahead] and plan["reviews"] == 1


def test_memory_units_are_private(bio, make_client):
    bio.post("/api/fsrs/units", json={"task_id": bio.bio, "enabled": True})
    other = make_client()
    assert other.post("/api/fsrs/review", json={"task_id": bio.bio, "rating": "good"}).status_code == 404
    assert other.post("/api/fsrs/units", json={"task_id": bio.bio, "enabled": False}).status_code == 404
    assert other.get("/api/fsrs/units").get_json()["units"] == []


def test_finishing_a_session_on_a_memory_unit_asks_for_a_rating_and_units_can_be_disabled(bio):
    bio.post("/api/fsrs/units", json={"task_id": bio.bio, "enabled": True})
    sid = bio.post("/focus/start", json={"task_id": bio.bio, "planned_minutes": 25}).get_json()["session_id"]
    done = bio.post("/focus/complete", json={"session_id": sid}).get_json()
    assert done["memory_review"]["task_id"] == bio.bio and done["memory_review"]["ratings"] == ["again", "hard", "good", "easy"]
    plain = bio.post("/planner/add", json={"title": "Email TA"}).get_json()["task"]["id"]
    sid = bio.post("/focus/start", json={"task_id": plain}).get_json()["session_id"]
    assert bio.post("/focus/complete", json={"session_id": sid}).get_json()["memory_review"] is None
    assert bio.post("/api/fsrs/units", json={"task_id": bio.bio, "enabled": False}).get_json()["unit"] is None
    assert bio.get("/api/fsrs/units").get_json()["units"] == []


# --------------------------------------------------------------------------- risk forecast
def test_an_overloaded_week_is_at_risk_cached_and_recomputed_on_change(client, sql):
    for i in (1, 2):
        client.post("/planner/add", json={"title": f"Problem set {i}", "priority": 1, "estimated_minutes": 480,
                                          "due_date": soon(1)})
    risk = client.get("/api/risk/summary").get_json()
    assert risk["summary"]["at_risk"] >= 1 and risk["deadlines"][0]["probability"] >= 0.6 and risk["cached"] is False
    assert client.get("/api/risk/summary").get_json()["cached"] is True
    assert sql.scalar("SELECT COUNT(*) FROM risk_snapshots WHERE user_id = %s", client.user_id) == 1
    client.post("/planner/add", json={"title": "Reading", "estimated_minutes": 30, "due_date": soon(4)})
    assert client.get("/api/risk/summary").get_json()["cached"] is False
    compact = client.get("/api/risk/summary?compact=1").get_json()
    assert set(compact) == {"summary", "top_risks", "next_spike", "top_bottleneck", "required_daily_pace"}
    assert len(compact["top_risks"]) <= 3


def test_the_forecast_counts_the_study_blocks_already_planned_on_the_students_own_days(make_client, seed):
    c = make_client("America/New_York")
    task = c.post("/planner/add", json={"title": "Lab report", "estimated_minutes": 600, "due_date": soon(6)}).get_json()["task"]["id"]
    day = (NOW + timedelta(days=3)).replace(hour=0, minute=0, second=0, microsecond=0)
    for hours, minutes in ((2, 60), (18, 90), (21, 30)):          # 02:00 UTC is still the evening before in New York
        start = day + timedelta(hours=hours)
        seed.event(c.user_id, "Study: Lab report", utc(start), utc(start + timedelta(minutes=minutes)), source="ai", planner_task_id=task)
    planned = {d["date"]: d["planned_minutes"] for d in c.get("/api/risk/summary").get_json()["load"] if d["planned_minutes"]}
    assert planned == {(day - timedelta(days=1)).date().isoformat(): 60, day.date().isoformat(): 120}


def test_an_empty_account_is_on_track(client):
    assert client.get("/api/risk/summary").get_json()["summary"]["rescue_recommended"] is False


# --------------------------------------------------------------------------- Rescue My Week
@pytest.fixture
def crunch(client, seed):
    a = client.post("/planner/add", json={"title": "Data cleaning", "subject": "Stats", "priority": 1, "estimated_minutes": 240,
                                          "due_date": soon(2)}).get_json()["task"]["id"]
    b = client.post("/planner/add", json={"title": "Results", "subject": "Stats", "priority": 1, "estimated_minutes": 180,
                                          "due_date": soon(3)}).get_json()["task"]["id"]
    client.post(f"/api/intelligence/tasks/{b}/dependencies", json={"depends_on": [a]})
    client.post("/planner/add", json={"title": "Optional reading", "priority": 3, "estimated_minutes": 200})
    lec = (NOW + timedelta(days=1)).replace(hour=15, minute=0, second=0, microsecond=0)
    seed.event(client.user_id, "Lecture", utc(lec), utc(lec + timedelta(hours=2)), source="calendar")
    client.ids = (a, b)
    return client


def calendar_rows(sql, uid):
    return sql("SELECT id, start_time, end_time, is_deleted FROM events WHERE user_id = %s AND source = 'calendar' ORDER BY id", uid)


def study_count(sql, uid):
    return sql.scalar("SELECT COUNT(*) FROM events WHERE user_id = %s AND source <> 'calendar' AND is_deleted = 0", uid)


def test_three_prerequisite_safe_plans_side_by_side(crunch):
    a, b = crunch.ids
    body = crunch.post("/api/rescue/propose", json={}).get_json()
    assert [p["key"] for p in body["plans"]] == ["minimal_churn", "protected", "sprint"]
    assert all("metrics" in p and "pareto_optimal" in p for p in body["plans"])
    for p in body["plans"]:
        starts = [datetime.fromisoformat(x["start"]) for x in p["option"]["blocks"] if x["task_id"] == b]
        ends = [datetime.fromisoformat(x["end"]) for x in p["option"]["blocks"] if x["task_id"] == a]
        assert not starts or not ends or max(ends) <= min(starts), p["key"]


def test_apply_goes_through_the_revision_log_and_undo_restores_everything(crunch, sql):
    before = calendar_rows(sql, crunch.user_id)
    body = crunch.post("/api/rescue/propose", json={}).get_json()
    res = crunch.post("/api/rescue/apply", json={"proposal_id": body["proposal_id"], "plan": "minimal_churn"}).get_json()
    assert res["revision_id"] and sql.scalar("SELECT kind FROM ai_revisions WHERE id = %s", res["revision_id"]) == "rescue"
    assert calendar_rows(sql, crunch.user_id) == before                                 # calendar events untouched
    assert study_count(sql, crunch.user_id) == res["created"] > 0
    assert crunch.post("/api/rescue/apply", json={"proposal_id": body["proposal_id"], "plan": "sprint"}).status_code == 409
    undo = crunch.post(f"/api/intelligence/revisions/{res['revision_id']}/undo", json={})
    assert undo.status_code == 200 and study_count(sql, crunch.user_id) == 0


@pytest.mark.allows_500
def test_apply_is_atomic_when_something_fails_midway(crunch, sql, monkeypatch):
    body = crunch.post("/api/rescue/propose", json={}).get_json()

    def boom(self, *args, **kwargs):
        raise RuntimeError("disk full")
    monkeypatch.setattr(revisions.RevisionRecorder, "finish", boom)                      # after the blocks were written
    r = crunch.post("/api/rescue/apply", json={"proposal_id": body["proposal_id"], "plan": "protected"})
    assert r.status_code == 500 and "disk full" not in r.get_data(as_text=True)          # generic error, no internals
    monkeypatch.undo()
    assert study_count(sql, crunch.user_id) == 0                                         # rolled back, nothing half-applied
    assert sql.scalar("SELECT consumed_at FROM rescue_proposals WHERE id = %s", body["proposal_id"]) is None
    ok = crunch.post("/api/rescue/apply", json={"proposal_id": body["proposal_id"], "plan": "protected"})
    assert ok.status_code == 200                                                         # and it can still be applied


def test_a_schedule_change_after_proposing_is_stale_and_writes_nothing(crunch, sql):
    a, _b = crunch.ids
    fresh = crunch.post("/api/rescue/propose", json={}).get_json()
    sql.insert("events", user_id=crunch.user_id, title="Manual block", start_time=utc(NOW + timedelta(hours=30)),
               end_time=utc(NOW + timedelta(hours=31)), source="ai", planner_task_id=a)
    r = crunch.post("/api/rescue/apply", json={"proposal_id": fresh["proposal_id"], "plan": "protected"})
    assert r.status_code == 409 and r.get_json()["code"] == "PLAN_STALE"
    assert study_count(sql, crunch.user_id) == 1                                         # just the manual block


def test_a_block_dragged_while_the_rescue_is_being_planned_stays_there(crunch, sql, seed, monkeypatch):
    block = seed.event(crunch.user_id, "Study: Data cleaning", utc(NOW + timedelta(hours=30)), utc(NOW + timedelta(hours=31)),
                       source="ai", planner_task_id=crunch.ids[0])
    real, dragged = crisis_recovery.propose, utc(NOW + timedelta(hours=40))

    def propose(*args, **kw):
        plans = real(*args, **kw)
        sql("UPDATE events SET start_time = %s, end_time = %s WHERE id = %s", dragged, utc(NOW + timedelta(hours=41)), block)
        return plans
    monkeypatch.setattr(crisis_recovery, "propose", propose)
    proposal = crunch.post("/api/rescue/propose", json={}).get_json()["proposal_id"]
    r = crunch.post("/api/rescue/apply", json={"proposal_id": proposal, "plan": "protected"})
    assert (r.status_code, r.get_json()["code"]) == (409, "PLAN_STALE")
    assert sql.one("SELECT start_time, is_deleted FROM events WHERE id = %s", block) == {"start_time": dragged, "is_deleted": 0}


@pytest.mark.parametrize("body", [{"plan": "yolo"}, {"plan": None}, {}])
def test_bad_plan_keys_are_400(crunch, body):
    pid = crunch.post("/api/rescue/propose", json={}).get_json()["proposal_id"]
    assert crunch.post("/api/rescue/apply", json={"proposal_id": pid, **body}).status_code == 400


def test_bad_proposal_ids_and_other_students_proposals(crunch, make_client):
    pid = crunch.post("/api/rescue/propose", json={}).get_json()["proposal_id"]
    assert make_client().post("/api/rescue/apply", json={"proposal_id": pid, "plan": "sprint"}).status_code == 404
    assert crunch.post("/api/rescue/apply", json={"proposal_id": "x", "plan": "sprint"}).status_code == 400


def test_rescue_is_rate_limited_and_an_empty_week_needs_no_rescue(crunch, quota_used):
    quota_used(crunch.user_id, "rescue plans", cognitive_api.RESCUE_PER_MINUTE)
    r = crunch.post("/api/rescue/propose", json={})
    assert r.status_code == 429 and r.get_json()["code"] == "RATE_LIMITED"


def test_nothing_to_rescue_is_a_friendly_empty(make_client):
    assert make_client().post("/api/rescue/propose", json={}).get_json().get("empty") is True


def test_rescue_plans_respect_active_hard_rules(crunch):
    crunch.post("/api/rules", json={"lisp_code": '(defrule no-late-stats :hard (task slot) (not (and (string-equal '
                                                 '(task-course task) "Stats") (>= (slot-hour slot) 17.0))))'})
    body = crunch.post("/api/rescue/propose", json={}).get_json()
    a, b = crunch.ids
    for p in body["plans"]:
        for blk in p["option"]["blocks"]:
            if blk["task_id"] in (a, b):                                                 # the two Stats tasks (UTC user)
                assert datetime.fromisoformat(blk["start"]).hour < 17, (p["key"], blk["start"])

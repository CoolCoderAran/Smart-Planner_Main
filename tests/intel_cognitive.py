"""Cognitive Engine v3 over HTTP + PostgreSQL: migration, telemetry profile + override feeding the
optimizer, FSRS units / reviews / review blocks in rebalance / focus-completion prompt, cached risk
forecast, and Rescue My Week (three plans, apply through the revision log, undo, stale + ownership).

    cd <repo> && DATABASE_URL=postgresql://sp:sp@localhost/spdb timeout 90 python tests/intel_cognitive.py
Use a THROWAWAY database."""
from datetime import datetime, timedelta, timezone

from intel_common import check, summary, client, one, q, jdump, add_task, add_event
import db

db.ensure_sql_migrations()
NOW = datetime.now(timezone.utc)


def utc(dt):
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def finished_task(uid, title, subject, est, actual, days_ago=2, hour=10, status="completed", paused=0):
    tid = one("""INSERT INTO planner_tasks (user_id, title, subject, estimated_minutes, completed, completed_at)
                 VALUES (%s, %s, %s, %s, 1, now()) RETURNING id""", uid, title, subject, est)["id"]
    start = (NOW - timedelta(days=days_ago)).replace(hour=hour, minute=0, second=0, microsecond=0)
    q("""INSERT INTO focus_sessions (user_id, task_id, started_at, completed_at, duration_minutes, status, total_paused_seconds)
         VALUES (%s, %s, %s, %s, %s, %s, %s)""", uid, tid, utc(start), utc(start + timedelta(minutes=actual + paused)),
      actual, status, paused * 60)
    return tid


def soon(days, hour=23):
    return (NOW + timedelta(days=days)).date().isoformat()


print("== migration")
tables = {r["table_name"] for r in q("SELECT table_name FROM information_schema.tables WHERE table_name = ANY(%s)",
                                       ["user_velocity_profiles", "user_energy_curves", "fsrs_states", "risk_snapshots", "rescue_proposals"])}
check("0003 creates the cognitive tables", len(tables) == 5, tables)
check("planner_tasks.calibration_opt_out added", one("""SELECT 1 AS ok FROM information_schema.columns
       WHERE table_name = 'planner_tasks' AND column_name = 'calibration_opt_out'""") is not None)

print("== telemetry: velocity learned from focus sessions")
c = client()
for i in range(6):
    finished_task(c.user_id, f"Calc PS {i}", "Calc", 60, 90, days_ago=i + 1, hour=9)
for i in range(4):
    finished_task(c.user_id, f"History reading {i}", "History", 60, 48, days_ago=i + 1, hour=15)
finished_task(c.user_id, "Forgot the timer", "Calc", 30, 600, days_ago=1, hour=22)          # outlier
open_calc = c.post("/planner/add", json={"title": "Calc PS 7", "subject": "Calc", "estimated_minutes": 60,
                                         "due_date": soon(5)}).get_json()["task"]["id"]
prof = c.get("/api/telemetry/profile").get_json()
courses = {x["course"]: x for x in prof["courses"]}
check("course multipliers: calc slower, history faster", courses["calc"]["multiplier"] > 1.2 > 1.0 > courses["history"]["multiplier"],
      jdump(prof["courses"]))
check("one forgotten 10-hour timer doesn't wreck the calc estimate", courses["calc"]["multiplier"] < 1.7)
cal = next(x for x in prof["calibrations"] if x["task_id"] == open_calc)
check("calibration pill text for the open calc task", cal["basis"] == "course" and cal["minutes"] > 70
      and cal["text"].startswith("Est 60m -> Adjusted ") and "#calc sessions" in cal["text"], jdump(cal))
check("24-hour energy curve exposed for charts", len(prof["energy_curve"]) == 24 and prof["energy_curve"][9]["samples"] >= 6)
rows = q("SELECT scope_type, scope_key FROM user_velocity_profiles WHERE user_id = %s ORDER BY 1, 2", c.user_id)
check("profile persisted per scope", {("global", "*"), ("course", "calc"), ("course", "history")} <= {(r["scope_type"], r["scope_key"]) for r in rows})
check("energy curve persisted", one("SELECT COUNT(*) AS n FROM user_energy_curves WHERE user_id = %s", c.user_id)["n"] == 24)

plan = c.post("/api/intelligence/rebalance", json={"time_budget_ms": 250}).get_json()
planned = sum(b["minutes"] for b in plan["options"][0]["blocks"] if b["task_id"] == open_calc)
check("rebalance plans the calibrated duration", planned >= cal["minutes"] - 5, (planned, cal["minutes"]))
r = c.post("/api/telemetry/override", json={"task_id": open_calc, "use_my_estimate": True})
check("one-click override", r.status_code == 200 and r.get_json()["calibration"]["opt_out"] is True
      and r.get_json()["calibration"]["applied_minutes"] == 60)
plan = c.post("/api/intelligence/rebalance", json={"time_budget_ms": 250}).get_json()
planned = sum(b["minutes"] for b in plan["options"][0]["blocks"] if b["task_id"] == open_calc)
check("...and rebalance now uses the student's own estimate", 55 <= planned <= 65, planned)
details = c.get(f"/planner/task/{open_calc}/details").get_json()
check("inspector gets the calibration + memory payloads", details["calibration"]["opt_out"] is True
      and details["memory"]["enabled"] is False)
check("override of someone else's task -> 404", client().post("/api/telemetry/override", json={"task_id": open_calc}).status_code == 404)

print("== FSRS memory units")
c2 = client()
bio = c2.post("/planner/add", json={"title": "Bio midterm", "subject": "Biology", "estimated_minutes": 60,
                                    "due_date": soon(12)}).get_json()["task"]["id"]
d = c2.get(f"/planner/task/{bio}/details").get_json()
check("exam-looking task is suggested as a memory unit", d["memory"]["suggested"] is True and d["memory"]["enabled"] is False)
r = c2.post("/api/fsrs/units", json={"task_id": bio, "enabled": True})
check("enable unit -> due for a first review now", r.status_code == 200 and r.get_json()["unit"]["due"] is True)
r = c2.post("/api/fsrs/review", json={"task_id": bio, "rating": "good"})
unit = r.get_json()["unit"]
check("Good on first review -> ~3.7 day interval", r.status_code == 200 and 3.5 < unit["interval_days"] < 3.9
      and unit["reps"] == 1 and "Next review in" in r.get_json()["message"], jdump(r.get_json()))
nxt = datetime.fromisoformat(unit["next_review_at"])
plan = c2.post("/api/intelligence/rebalance", json={"time_budget_ms": 250}).get_json()
reviews = [b for b in plan["options"][0]["blocks"] if b.get("kind") == "review"]
check("rebalance injects the review block, mapped to the real task", plan["reviews"] == 1 and len(reviews) == 1
      and reviews[0]["task_id"] == bio and reviews[0]["title"] == "Review: Bio midterm", jdump(plan["options"][0]["blocks"]))
start = datetime.fromisoformat(reviews[0]["start"]).astimezone(timezone.utc)
check("...placed just before retention drops below 90%", nxt - timedelta(days=1.5) <= start <= nxt, (start, nxt))
r = c2.post("/api/intelligence/rebalance/apply", json={"proposal_id": plan["proposal_id"], "option": plan["best"]})
check("applying writes the review block to the calendar", r.status_code == 200
      and one("SELECT COUNT(*) AS n FROM events WHERE user_id = %s AND title = 'Review: Bio midterm' AND is_deleted = 0",
              c2.user_id)["n"] == 1)
again = c2.post("/api/fsrs/review", json={"task_id": bio, "rating": "again"}).get_json()["unit"]
check("Again contracts the interval and counts a lapse", again["interval_days"] < unit["interval_days"] and again["lapses"] == 1)
check("bad rating -> 400", c2.post("/api/fsrs/review", json={"task_id": bio, "rating": "meh"}).status_code == 400)
check("someone else's unit -> 404", client().post("/api/fsrs/review", json={"task_id": bio, "rating": "good"}).status_code == 404)
units = c2.get("/api/fsrs/units").get_json()["units"]
check("units list with live retrievability", units[0]["task_id"] == bio and units[0]["retrievability"] is not None)

sid = c2.post("/focus/start", json={"task_id": bio, "planned_minutes": 25}).get_json()["session_id"]
done = c2.post("/focus/complete", json={"session_id": sid}).get_json()
check("finishing a session on a memory unit asks for a 1-tap rating", done["memory_review"]["task_id"] == bio
      and done["memory_review"]["ratings"] == ["again", "hard", "good", "easy"])
plain = c2.post("/planner/add", json={"title": "Email TA"}).get_json()["task"]["id"]
sid = c2.post("/focus/start", json={"task_id": plain}).get_json()["session_id"]
check("...and not for ordinary tasks", c2.post("/focus/complete", json={"session_id": sid}).get_json()["memory_review"] is None)
check("disable unit", c2.post("/api/fsrs/units", json={"task_id": bio, "enabled": False}).get_json()["unit"] is None
      and c2.get("/api/fsrs/units").get_json()["units"] == [])

print("== risk forecast")
c3 = client()
for i in (1, 2):
    c3.post("/planner/add", json={"title": f"Problem set {i}", "priority": 1, "estimated_minutes": 480, "due_date": soon(1)})
risk = c3.get("/api/risk/summary").get_json()
check("overload -> deadlines at risk with probabilities", risk["summary"]["at_risk"] >= 1 and risk["deadlines"][0]["probability"] >= 0.6
      and risk["cached"] is False, jdump(risk["summary"]))
check("second call served from the snapshot", c3.get("/api/risk/summary").get_json()["cached"] is True
      and one("SELECT COUNT(*) AS n FROM risk_snapshots WHERE user_id = %s", c3.user_id)["n"] == 1)
c3.post("/planner/add", json={"title": "Reading", "estimated_minutes": 30, "due_date": soon(4)})
check("a task change recomputes it", c3.get("/api/risk/summary").get_json()["cached"] is False)
compact = c3.get("/api/risk/summary?compact=1").get_json()
check("compact payload for the dashboard panel", set(compact) == {"summary", "top_risks", "next_spike", "top_bottleneck",
                                                                  "required_daily_pace"} and len(compact["top_risks"]) <= 3)
check("empty account -> on track", client().get("/api/risk/summary").get_json()["summary"]["rescue_recommended"] is False)

print("== Rescue My Week")
c4 = client()
due = soon(2)
a = c4.post("/planner/add", json={"title": "Data cleaning", "subject": "Stats", "priority": 1, "estimated_minutes": 240,
                                  "due_date": due}).get_json()["task"]["id"]
b = c4.post("/planner/add", json={"title": "Results", "subject": "Stats", "priority": 1, "estimated_minutes": 180,
                                  "due_date": soon(3)}).get_json()["task"]["id"]
c4.post(f"/api/intelligence/tasks/{b}/dependencies", json={"depends_on": [a]})
c4.post("/planner/add", json={"title": "Optional reading", "priority": 3, "estimated_minutes": 200})
lec_start = (NOW + timedelta(days=1)).replace(hour=15, minute=0, second=0, microsecond=0)
lecture = add_event(c4.user_id, "Lecture", utc(lec_start), utc(lec_start + timedelta(hours=2)))
calendar_before = q("SELECT id, start_time, end_time, is_deleted FROM events WHERE user_id = %s AND source = 'calendar' ORDER BY id", c4.user_id)
r = c4.post("/api/rescue/propose", json={})
body = r.get_json()
check("three plans side by side", r.status_code == 200 and [p["key"] for p in body["plans"]] == ["minimal_churn", "protected", "sprint"]
      and all("metrics" in p and "pareto_optimal" in p for p in body["plans"]), jdump(body)[:300])
for p in body["plans"]:
    order = {}
    for blk in p["option"]["blocks"]:
        order.setdefault(blk["task_id"], []).append(datetime.fromisoformat(blk["start"]))
    ends = {blk["task_id"]: datetime.fromisoformat(blk["end"]) for blk in p["option"]["blocks"]}
    ok = b not in order or a not in ends or max(e for t, e in ends.items() if t == a) <= min(order[b])
    check(f"{p['key']}: prerequisite-safe", ok)
r = c4.post("/api/rescue/apply", json={"proposal_id": body["proposal_id"], "plan": "minimal_churn"})
res = r.get_json()
check("apply records a 'rescue' revision", r.status_code == 200 and res["revision_id"]
      and one("SELECT kind FROM ai_revisions WHERE id = %s", res["revision_id"])["kind"] == "rescue", jdump(res))
check("calendar events untouched", q("SELECT id, start_time, end_time, is_deleted FROM events WHERE user_id = %s AND source = 'calendar' ORDER BY id",
                                     c4.user_id) == calendar_before)
created = one("SELECT COUNT(*) AS n FROM events WHERE user_id = %s AND source <> 'calendar' AND is_deleted = 0", c4.user_id)["n"]
check("study blocks created", created == res["created"] and created > 0)
check("can't apply the same proposal twice", c4.post("/api/rescue/apply", json={"proposal_id": body["proposal_id"],
                                                                                 "plan": "sprint"}).status_code == 409)
undo = c4.post(f"/api/intelligence/revisions/{res['revision_id']}/undo", json={})
check("undo through the existing revision log", undo.status_code == 200
      and one("SELECT COUNT(*) AS n FROM events WHERE user_id = %s AND source <> 'calendar' AND is_deleted = 0", c4.user_id)["n"] == 0,
      jdump(undo.get_json()))
fresh = c4.post("/api/rescue/propose", json={}).get_json()
q("""INSERT INTO events (user_id, title, start_time, end_time, source, planner_task_id) VALUES (%s, 'Manual block', %s, %s, 'ai', %s)""",
  c4.user_id, utc(NOW + timedelta(hours=30)), utc(NOW + timedelta(hours=31)), a)
r = c4.post("/api/rescue/apply", json={"proposal_id": fresh["proposal_id"], "plan": "protected"})
check("a schedule change after proposing -> PLAN_STALE, nothing written", r.status_code == 409 and r.get_json()["code"] == "PLAN_STALE")
check("bad plan key -> 400", c4.post("/api/rescue/apply", json={"proposal_id": c4.post("/api/rescue/propose", json={}).get_json()["proposal_id"],
                                                                  "plan": "yolo"}).status_code == 400)
check("someone else's proposal -> 404", client().post("/api/rescue/apply", json={"proposal_id": fresh["proposal_id"],
                                                                                  "plan": "sprint"}).status_code == 404)
import cognitive_api
q("INSERT INTO rescue_proposals (user_id, payload) SELECT %s, '{}'::jsonb FROM generate_series(1, %s)",
  c4.user_id, cognitive_api.RESCUE_PER_MINUTE)
r = c4.post("/api/rescue/propose", json={})
check("rate limit", r.status_code == 429 and r.get_json()["code"] == "RATE_LIMITED")
check("nothing to rescue -> friendly empty", client().post("/api/rescue/propose", json={}).get_json().get("empty") is True)

summary()

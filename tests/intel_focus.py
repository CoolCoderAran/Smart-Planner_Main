"""Focus Mode Execution Cockpit over HTTP + PostgreSQL: migration 0004, session telemetry (estimate,
calibrated length, time-of-day bucket, pause count, abandon flag), the cockpit context (Next Up
queue, why-now reasons, FSRS previews), heartbeat + extend + drift, the Minimal Churn shift through
the revision log (and its Undo), and the post-session check-in (done / progress / follow-up,
FSRS rating, reflection into the task notes, velocity update).

    cd <repo> && DATABASE_URL=postgresql://sp:sp@localhost/spdb timeout 60 python tests/intel_focus.py
Use a THROWAWAY database."""
from datetime import datetime, timedelta, timezone

from intel_common import check, summary, client, one, q, jdump, add_task, add_event
import db

db.ensure_sql_migrations()
NOW = datetime.now(timezone.utc)


def utc(dt):
    return dt.strftime("%Y-%m-%d %H:%M:%S")


print("== migration")
cols = {r["column_name"] for r in q("SELECT column_name FROM information_schema.columns WHERE table_name = 'focus_sessions'")}
check("0004 adds the session telemetry columns", {"pause_count", "est_minutes", "calibrated_minutes", "time_bucket",
                                                   "extended_minutes", "last_heartbeat_at", "client_active_seconds",
                                                   "outcome"} <= cols, sorted(cols))
check("0004 recorded", one("SELECT 1 AS ok FROM schema_migrations WHERE version = '0004_focus_cockpit'") is not None)

print("== page")
c = client()
uid = c.user_id
page = c.raw.get("/focus").get_data(as_text=True)
check("/focus renders the cockpit and keeps the legacy hooks (stats, history, notepad, ambient)",
      all(f'id="{i}"' in page for i in ("focusCockpit", "timerDisplay", "btnPrimary", "btnPause", "btnEnd", "modeSelect",
                                        "taskSelect", "fxComplete", "fxPlus5", "fxDrift", "fxCtx", "fxCheckin", "todayMinutes",
                                        "sessionHistoryBody", "brainDumpNotes", "audioRain")))
check("/study still serves the same page", c.raw.get("/study").status_code == 200)

print("== session telemetry")
q("UPDATE users SET timezone = 'UTC' WHERE id = %s", uid)
calc = add_task(uid, "Calc PS 7", minutes=45, priority=1, due=(NOW + timedelta(days=2)).date().isoformat())
q("UPDATE planner_tasks SET subject = 'Calc' WHERE id = %s", calc)
lab = add_task(uid, "Lab report", minutes=60, due=(NOW + timedelta(days=3)).date().isoformat())
q("INSERT INTO task_dependencies (user_id, task_id, depends_on_task_id) VALUES (%s, %s, %s)", uid, lab, calc)
sub = add_task(uid, "Problems 1-5", minutes=15, parent=calc)
r = c.post("/focus/start", json={"task_id": calc, "mode": "countdown", "planned_minutes": 45})
start = r.get_json()
check("start snapshots estimate, calibrated length and time bucket", r.status_code == 200 and start["est_minutes"] == 45
      and start["calibrated_minutes"] == 45 and start["time_bucket"] in ("morning", "afternoon", "evening", "night"), jdump(start))
sid = start["session_id"]
c.post("/focus/pause", json={"session_id": sid}); c.post("/focus/resume", json={"session_id": sid})
c.post("/focus/pause", json={"session_id": sid}); c.post("/focus/resume", json={"session_id": sid})
check("pauses are counted", one("SELECT pause_count FROM focus_sessions WHERE id = %s", sid)["pause_count"] == 2)
act = c.get("/focus/active").get_json()["active"]
check("/focus/active restores the telemetry fields", act["pause_count"] == 2 and act["calibrated_minutes"] == 45)

print("== cockpit context")
add_event(uid, "Study: Calc PS 7", utc(NOW - timedelta(minutes=10)), utc(NOW + timedelta(minutes=40)), source="ai", task=calc)
add_event(uid, "Study: Lab report", utc(NOW + timedelta(minutes=50)), utc(NOW + timedelta(minutes=100)), source="ai", task=lab)
ctx = c.get(f"/focus/cockpit?task_id={calc}").get_json()
check("Next Up queue follows the MCTS blocks first", [x["task_id"] for x in ctx["queue"][:2]] == [calc, lab]
      and ctx["queue"][0]["live"] and ctx["queue"][0]["source"] == "mcts", jdump(ctx["queue"]))
t = ctx["task"]
check("task context: subtasks, notes, calibration", t["subtasks"][0]["id"] == sub and t["calibration"]["estimate"] == 45
      and "applied_minutes" in t["calibration"])
check("why-now reasons name the block and what it unlocks", any(x.startswith("Scheduled block until") for x in t["why"]["chips"])
      and "Unlocks Lab report" in t["why"]["chips"] and t["why"]["headline"], jdump(t["why"]))
check("ordinary task: no FSRS bar, previews still computed", t["memory"]["rate"] is False
      and t["memory"]["preview"]["again"]["days"] < t["memory"]["preview"]["easy"]["days"])
check("another user's task -> 404", client().get(f"/focus/cockpit?task_id={calc}").status_code == 404)
check("no task: just the queue", c.get("/focus/cockpit").get_json()["task"] is None)

print("== heartbeat, extend, drift")
hb = c.post("/focus/heartbeat", json={"session_id": sid, "active_seconds": 99999}).get_json()
row = one("SELECT last_heartbeat_at, client_active_seconds FROM focus_sessions WHERE id = %s", sid)
check("heartbeat stores last-seen + clamps the tab's active time", hb["success"] and row["last_heartbeat_at"] is not None
      and row["client_active_seconds"] <= hb["server_elapsed_seconds"] + 5, jdump(hb))
check("still inside the slot: no drift", hb["drift"] and hb["drift"]["drift"] is False)
ext = c.post("/focus/extend", json={"session_id": sid, "minutes": 15}).get_json()
check("+15 extends the plan and runs the drift check", ext["planned_minutes"] == 60 and ext["extended_minutes"] == 15
      and ext["drift"]["reason"] == "extended", jdump(ext))
check("extend validates minutes", c.post("/focus/extend", json={"session_id": sid, "minutes": 0}).status_code == 400)
# Rewind: the session started 75 min ago in a slot that ended 20 min ago; Lab report starts in 10 min.
q("UPDATE focus_sessions SET started_at = %s, total_paused_seconds = 0 WHERE id = %s", utc(NOW - timedelta(minutes=75)), sid)
q("UPDATE events SET start_time = %s, end_time = %s WHERE user_id = %s AND planner_task_id = %s",
  utc(NOW - timedelta(minutes=75)), utc(NOW - timedelta(minutes=20)), uid, calc)
q("UPDATE events SET start_time = %s, end_time = %s WHERE user_id = %s AND planner_task_id = %s",
  utc(NOW + timedelta(minutes=10)), utc(NOW + timedelta(minutes=60)), uid, lab)
d = c.get(f"/focus/drift?session_id={sid}").get_json()
check("15+ min past the MCTS slot -> drift chip naming the next block", d["drift"] and d["reason"] == "overrun"
      and d["overrun_minutes"] >= 19 and d["can_shift"] and d["conflict"]["title"] == "Lab report"
      and d["message"].startswith("Overruns your "), jdump(d))
lab_before = one("SELECT id, start_time FROM events WHERE user_id = %s AND planner_task_id = %s AND is_deleted = 0", uid, lab)

print("== shift the rest of today (revision log + undo)")
s = c.post("/focus/drift/shift", json={"session_id": sid})
shift = s.get_json()
lab_after = one("SELECT start_time FROM events WHERE id = %s AND is_deleted = 0", lab_before["id"])
busy_until = datetime.fromisoformat(shift.get("busy_until", NOW.isoformat()))
check("shift applies a Minimal Churn plan as one revision", s.status_code == 200 and shift["revision_id"]
      and shift["shifted"] and shift["shifted"][0]["title"] == "Lab report" and shift["moved"] >= 1, jdump(shift))
check("the colliding block now starts after the session", lab_after is not None
      and datetime.fromisoformat(str(lab_after["start_time"])).replace(tzinfo=timezone.utc)
      >= busy_until.astimezone(timezone.utc).replace(second=0, microsecond=0),
      jdump({"after": lab_after, "busy": busy_until}))
rev = one("SELECT kind, summary FROM ai_revisions WHERE id = %s", shift["revision_id"]) if shift.get("revision_id") else None
check("revision is undoable from the log", rev is not None and rev["summary"].startswith("Shifted"), jdump(rev))
u = c.post(f"/api/intelligence/revisions/{shift['revision_id']}/undo", json={})
restored = one("SELECT start_time FROM events WHERE id = %s", lab_before["id"])
check("Undo puts the block back", u.status_code == 200 and restored["start_time"] == lab_before["start_time"],
      f"{u.status_code} {u.get_data(as_text=True)[:200]}")
check("someone else's session can't be shifted", client().post("/focus/drift/shift", json={"session_id": sid}).status_code == 404)

print("== complete + check-in")
check("check-in before completing -> 409", c.post("/focus/checkin", json={"session_id": sid, "outcome": "done"}).status_code == 409)
done = c.post("/focus/complete", json={"session_id": sid, "client_active_seconds": 50 * 60}).get_json()
check("completion credits the tab's own active time (lower than wall clock)", done["minutes"] == 50, jdump(done))
ck = c.post("/focus/checkin", json={"session_id": sid, "outcome": "done", "reflection": "  Stuck on   #4 limits  "}).get_json()
task = one("SELECT completed, notes FROM planner_tasks WHERE id = %s", calc)
check("Mark done completes the task and its subtasks", ck["task_completed"] and task["completed"] == 1
      and one("SELECT completed FROM planner_tasks WHERE id = %s", sub)["completed"] == 1)
check("reflection lands in the task notes (Planner inspector)", "Stuck on #4 limits" in (task["notes"] or "")
      and task["notes"].startswith("[Focus "), task["notes"])
srow = one("SELECT outcome, note, duration_minutes FROM focus_sessions WHERE id = %s", sid)
check("session outcome + note recorded", srow["outcome"] == "done" and srow["note"] == "Stuck on #4 limits")
check("velocity before/after reported", ck["velocity"]["before"] and ck["velocity"]["after"]
      and ck["velocity"]["after"]["samples"] >= 1, jdump(ck["velocity"]))
check("a second check-in is refused", c.post("/focus/checkin", json={"session_id": sid, "outcome": "done"}).status_code == 409)

print("== FSRS rating + follow-up")
quiz = add_task(uid, "Bio quiz flashcards", minutes=30)
sid2 = c.post("/focus/start", json={"task_id": quiz, "mode": "pomodoro", "planned_minutes": 25}).get_json()["session_id"]
mem = c.get(f"/focus/cockpit?task_id={quiz}").get_json()["task"]["memory"]
check("quiz task shows the 1-tap rating bar with previews", mem["rate"] and mem["suggested"]
      and mem["preview"]["good"]["label"], jdump(mem))
c.post("/focus/complete", json={"session_id": sid2})
check("bad rating rejected", c.post("/focus/checkin", json={"session_id": sid2, "outcome": "progress", "rating": "meh"}).status_code == 400)
ck2 = c.post("/focus/checkin", json={"session_id": sid2, "outcome": "followup", "rating": "good",
                                     "followup_title": "Redo cell cycle cards"}).get_json()
state = one("SELECT reps, last_rating, next_review_at FROM fsrs_states WHERE task_id = %s", quiz)
check("rating persisted in fsrs_states with the previewed interval", state and state["reps"] == 1 and state["last_rating"] == 3
      and ck2["review"]["label"] == mem["preview"]["good"]["label"], jdump(ck2["review"]))
fu = one("SELECT title, completed FROM planner_tasks WHERE id = %s", ck2["followup"]["id"])
check("Add follow-up creates the next task and completes this one", fu["title"] == "Redo cell cycle cards" and fu["completed"] == 0
      and ck2["task_completed"])

print("== progress, abandon, general focus, flowtime")
essay = add_task(uid, "History essay", minutes=90)
sid3 = c.post("/focus/start", json={"task_id": essay, "mode": "flowtime", "planned_minutes": 90}).get_json()["session_id"]
check("flowtime has no planned end", one("SELECT planned_minutes, mode FROM focus_sessions WHERE id = %s", sid3)
      == {"planned_minutes": None, "mode": "flowtime"})
check("flowtime can't be extended", c.post("/focus/extend", json={"session_id": sid3, "minutes": 5}).status_code == 409)
q("UPDATE focus_sessions SET started_at = %s WHERE id = %s", utc(NOW - timedelta(hours=9)), sid3)
cal3 = one("SELECT calibrated_minutes FROM focus_sessions WHERE id = %s", sid3)["calibrated_minutes"]
flow = c.post("/focus/complete", json={"session_id": sid3}).get_json()
check("a forgotten stopwatch is clamped before it's logged", cal3 and flow["minutes"] == max(180, 3 * cal3) < 9 * 60,
      jdump({"flow": flow, "calibrated": cal3}))
ck3 = c.post("/focus/checkin", json={"session_id": sid3, "outcome": "progress"}).get_json()
check("Log progress keeps the task open", not ck3["task_completed"] and one("SELECT completed FROM planner_tasks WHERE id = %s", essay)["completed"] == 0)
sid4 = c.post("/focus/start", json={"task_id": essay, "planned_minutes": 25}).get_json()["session_id"]
c.post("/focus/pause", json={"session_id": sid4})
c.post("/focus/abandon", json={"session_id": sid4})
ab = one("SELECT status, outcome, pause_count, paused_at FROM focus_sessions WHERE id = %s", sid4)
check("abandon flag + pause folded in", ab == {"status": "abandoned", "outcome": "abandoned", "pause_count": 1, "paused_at": None}, jdump(ab))
sid5 = c.post("/focus/start", json={}).get_json()["session_id"]
c.post("/focus/complete", json={"session_id": sid5})
check("general focus: progress check-in works, done needs a task",
      c.post("/focus/checkin", json={"session_id": sid5, "outcome": "done"}).status_code == 409
      and c.post("/focus/checkin", json={"session_id": sid5, "outcome": "progress"}).status_code == 200)
check("energy curve refreshed from completed + abandoned sessions",
      (one("SELECT COALESCE(SUM(sample_count), 0) AS n FROM user_energy_curves WHERE user_id = %s", uid)["n"] or 0) >= 4)

summary()

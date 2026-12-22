"""Analytics hub over HTTP + PostgreSQL: migration 0005, /api/analytics/summary (ranges, course
filter, empty account), Mastery badges (unlock from real telemetry, persisted, sample rows ignored,
unlock-toast acknowledgement), export, and the unchanged legacy /api/analytics.

    cd <repo> && DATABASE_URL=postgresql://sp:sp@localhost/spdb timeout 60 python tests/intel_analytics.py
Use a THROWAWAY database."""
from datetime import datetime, timedelta, timezone

from intel_common import check, summary, client, one, q, jdump, app
import db

db.ensure_sql_migrations()
NOW = datetime.now(timezone.utc).replace(second=0, microsecond=0)


def utc(dt):
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def add_task(uid, title, subject, est, days_ago=None, due_days=None, completed=False):
    done = NOW - timedelta(days=days_ago) if completed else None
    due = (NOW + timedelta(days=due_days)).date().isoformat() if due_days is not None else None
    return one("""INSERT INTO planner_tasks (user_id, title, subject, estimated_minutes, due_date, due_time, completed, completed_at)
                  VALUES (%s, %s, %s, %s, %s, '23:59', %s, %s) RETURNING id""",
               uid, title, subject, est, due, 1 if completed else 0, utc(done) if done else None)["id"]


def add_session(uid, task, days_ago, minutes, hour=None, paused=0, pauses=0, sample=False, status="completed", calibrated=None):
    start = (NOW - timedelta(days=days_ago)).replace(hour=hour if hour is not None else 10, minute=0)
    if start > NOW:
        start = NOW - timedelta(hours=2)
    q("""INSERT INTO focus_sessions (user_id, task_id, started_at, completed_at, duration_minutes, status,
                                     total_paused_seconds, pause_count, is_sample, calibrated_minutes)
         VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
      uid, task, utc(start), utc(start + timedelta(minutes=minutes + paused // 60)), minutes, status, paused, pauses, sample, calibrated)


print("== migration")
cols = {r["column_name"] for r in q("SELECT column_name FROM information_schema.columns WHERE table_name = 'achievements'")}
check("0005 adds category / track / tier / sort_order", {"category", "track", "tier", "sort_order"} <= cols, sorted(cols))
check("user_achievements.seen_at added", one("""SELECT 1 AS ok FROM information_schema.columns
       WHERE table_name = 'user_achievements' AND column_name = 'seen_at'""") is not None)

print("== brand-new account")
c0 = client()
s0 = c0.get("/api/analytics/summary").get_json()
check("summary works with no data at all", s0["new_account"] and s0["kpis"]["focus"]["minutes"] == 0
      and s0["kpis"]["focus"]["delta_pct"] is None and s0["kpis"]["on_time"]["rate"] is None, jdump(s0["kpis"]))
check("empty heatmap, energy, calibration, retention", s0["heatmap"]["empty"] and len(s0["heatmap"]["cells"]) == 84
      and not s0["energy"]["ready"] and s0["calibration"]["empty"] and s0["retention"]["empty"])
check("starter prompts instead of zero-filled wins", s0["wins"]["starter"] and len(s0["wins"]["items"]) == 3)
check("weekly goal from Settings (2h x 7 days)", s0["goal"]["target_minutes"] == 840 and s0["goal"]["percent"] == 0)
a0 = c0.get("/api/achievements").get_json()
check("no badges yet, an achievable next one", a0["unlocked"] == 0 and a0["total"] == 12 and not a0["new"]
      and a0["next"]["id"] == "mastery_flow_master", jdump(a0.get("next")))

print("== aggregation, ranges, course filter")
c = client()
uid = c.user_id
calc = [add_task(uid, f"Calc PS {i}", "Calc", 60, days_ago=i, due_days=-i + 1, completed=True) for i in range(1, 4)]
bio = add_task(uid, "Bio lab", "Biology", 45, days_ago=2, due_days=-4, completed=True)          # finished late
for i, t in enumerate(calc):
    add_session(uid, t, i + 1, 75, hour=9, calibrated=75)
add_session(uid, bio, 2, 50, hour=20, paused=600, pauses=2)
add_session(uid, calc[0], 9, 60, hour=9)                     # previous 7-day window
add_session(uid, None, 0, 30, hour=11)                       # general focus today
add_session(uid, None, 1, 300, sample=True)                  # onboarding sample row
s = c.get("/api/analytics/summary?range=7d").get_json()
k = s["kpis"]
check("focus hours in range + delta vs previous 7 days", k["focus"]["minutes"] == 75 * 3 + 50 + 30 + 300
      and k["focus"]["previous_minutes"] == 60 and k["focus"]["delta_pct"] == round((605 - 60) / 60 * 100), jdump(k["focus"]))
check("streak counts consecutive study days", k["streak"]["current"] >= 3 and k["streak"]["status"] in ("active", "pending"), jdump(k["streak"]))
check("on-time rate: the late Bio lab is the only miss", k["on_time"]["on_time"] == 3 and k["on_time"]["total"] == 4, jdump(k["on_time"]))
check("estimate accuracy over finished tasks", k["accuracy"]["tasks"] == 4 and 70 <= k["accuracy"]["raw"] <= 90, jdump(k["accuracy"]))
check("courses listed by focus time", [x["key"] for x in s["courses"]][:2] == ["calc", "biology"], jdump(s["courses"]))
cal = {r["course"]: r for r in s["calibration"]["courses"]}
check("calibration rows per course", cal["calc"]["estimate_minutes"] == 180 and cal["calc"]["actual_minutes"] == 225 + 60)
check("energy: the 9 AM window beats paused evening sessions", s["energy"]["peak"] and s["energy"]["peak"]["start"] <= 9 < s["energy"]["peak"]["end"],
      jdump(s["energy"]["peak"]))
check("weekly wins come from real data", not s["wins"]["starter"] and any("best focus day" in w for w in s["wins"]["items"]), jdump(s["wins"]))
bio_only = c.get("/api/analytics/summary?range=7d&course=Biology").get_json()
check("course filter applies to every metric", bio_only["course"] == "biology" and bio_only["kpis"]["focus"]["minutes"] == 50
      and bio_only["kpis"]["on_time"]["total"] == 1 and [r["course"] for r in bio_only["calibration"]["courses"]] == ["biology"])
check("streak stays global under a course filter", bio_only["kpis"]["streak"]["current"] == k["streak"]["current"])
allr = c.get("/api/analytics/summary?range=all").get_json()
check("All time has no comparison", allr["range"]["key"] == "all" and allr["kpis"]["focus"]["delta_pct"] is None
      and allr["kpis"]["focus"]["minutes"] == 665)
check("unknown range/course fall back safely", c.get("/api/analytics/summary?range=year&course=nope").get_json()["range"]["key"] == "7d"
      and c.get("/api/analytics/summary?course=nope").get_json()["course"] is None)
check("term range resolves", c.get("/api/analytics/summary?range=term").get_json()["range"]["label"].startswith("This term"))

print("== Mastery badges from real telemetry")
a = c.get("/api/achievements").get_json()
by = {b["id"]: b for b in a["badges"]}
check("Deep Diver (one 60+ min session) unlocked", by["mastery_deep_diver"]["unlocked"])
check("Flow Master (25+ min, zero pauses) unlocked", by["mastery_flow_master"]["unlocked"])
check("First Flame (3-day streak) unlocked", by["mastery_first_flame"]["unlocked"])
check("Calibrated Mind progresses from calibrated sessions", by["mastery_calibrated_mind"]["current"] == 3
      and by["mastery_calibrated_mind"]["progress_label"] == "3 / 5 sessions", jdump(by["mastery_calibrated_mind"]))
check("sample rows never earn badges", a["stats"]["longest_session"] == 75, jdump(a["stats"]))
check("new unlocks are flagged for the toast", {"mastery_deep_diver", "mastery_flow_master", "mastery_first_flame"} <= {b["id"] for b in a["new"]})
rows = q("SELECT achievement_id, seen_at FROM user_achievements WHERE user_id = %s AND achievement_id LIKE 'mastery%%'", uid)
check("unlocks persisted in user_achievements", len(rows) == a["unlocked"] and all(r["seen_at"] is None for r in rows))
check("seen requires a list", c.post("/api/achievements/seen", json={"ids": "x"}).status_code == 400)
check("someone else can't acknowledge my badges", c0.post("/api/achievements/seen", json={"ids": [b["id"] for b in a["new"]]}).get_json()["marked"] == 0)
r = c.post("/api/achievements/seen", json={"ids": [b["id"] for b in a["new"]]})
check("acknowledging marks them seen", r.status_code == 200 and r.get_json()["marked"] == len(a["new"]))
check("...so the toast shows once", c.get("/api/achievements").get_json()["new"] == [])
q("INSERT INTO symbolic_rules (user_id, name, kind, lisp_code) VALUES (%s, 'no-late-calc', 'hard', '(defrule no-late-calc :hard (task slot) t)')", uid)
q("INSERT INTO rescue_proposals (user_id, payload, consumed_at) VALUES (%s, '{}'::jsonb, now())", uid)
memo = add_task(uid, "Spanish vocab", "Spanish", 30)
q("INSERT INTO fsrs_states (user_id, task_id, reps, stability, difficulty, last_reviewed_at, next_review_at) VALUES (%s, %s, 10, 5, 5, now(), now() + interval '5 days')", uid, memo)
a2 = c.get("/api/achievements").get_json()
by2 = {b["id"]: b for b in a2["badges"]}
check("Rule Architect, Rescue Pilot, Memory Keeper unlock from the neuro-symbolic tables",
      all(by2[x]["unlocked"] for x in ("mastery_rule_architect", "mastery_rescue_pilot", "mastery_memory_keeper"))
      and {b["id"] for b in a2["new"]} == {"mastery_rule_architect", "mastery_rescue_pilot", "mastery_memory_keeper"}, jdump(a2["new"]))
q("DELETE FROM focus_sessions WHERE user_id = %s", uid)
a3 = c.get("/api/achievements").get_json()
check("earned badges stay earned when the streak later breaks", {b["id"] for b in a3["badges"] if b["unlocked"]} >= {"mastery_first_flame", "mastery_deep_diver"})
ret = c.get("/api/analytics/summary").get_json()["retention"]
check("FSRS retention panel lists active memory units", ret["units"] and ret["units"][0]["title"] == "Spanish vocab"
      and ret["units"][0]["retention"] is not None and ret["units"][0]["next_label"].startswith("in "), jdump(ret))

print("== check_achievements after a focus session also unlocks Mastery badges")
c2 = client()
t = add_task(c2.user_id, "Essay", "History", 60)
sid = c2.post("/focus/start", json={"task_id": t, "planned_minutes": 90}).get_json()["session_id"]
q("UPDATE focus_sessions SET started_at = %s WHERE id = %s", utc(NOW - timedelta(minutes=65)), sid)
c2.post("/focus/complete", json={"session_id": sid})
check("Deep Diver unlocked right after completing a 65-minute session",
      one("SELECT 1 AS ok FROM user_achievements WHERE user_id = %s AND achievement_id = 'mastery_deep_diver'", c2.user_id) is not None)

print("== export + legacy")
r = c.raw.get("/api/analytics/export?format=csv&range=7d", headers={"X-Requested-With": "XMLHttpRequest"})
lines = r.get_data(as_text=True).splitlines()
check("CSV export: header + one row per day", r.status_code == 200 and r.mimetype == "text/csv" and lines[0] == "date,focus_minutes,sessions,tasks_completed"
      and len(lines) == 8 and "attachment" in r.headers["Content-Disposition"], lines[:2])
j = c.raw.get("/api/analytics/export?format=json&range=30d&course=calc", headers={"X-Requested-With": "XMLHttpRequest"}).get_json()
check("JSON export carries the summary + daily rows", j["course"] == "calc" and len(j["daily"]) == 30 and "kpis" in j)
check("bad export format rejected", c.get("/api/analytics/export?format=xml").status_code == 400)
legacy = c.get("/api/analytics").get_json()
check("legacy /api/analytics unchanged and lists only classic badges", legacy["success"]
      and not any(x["id"].startswith("mastery_") for x in legacy["data"]["achievements"]) and "summary" in legacy["data"])
check("/analytics renders the hub", all(f'id="{i}"' in c.raw.get("/analytics").get_data(as_text=True)
                                       for i in ("anHub", "anHeat", "anEnergy", "anCal", "anGoalBar", "anBadgeGroups", "anWins", "anExportCsv")))
anon = app.test_client()
check("JSON endpoints require login", anon.get("/api/analytics/summary", headers={"X-Requested-With": "XMLHttpRequest"}).status_code == 401
      and anon.get("/api/achievements", headers={"X-Requested-With": "XMLHttpRequest"}).status_code == 401)

summary()

"""Syllabix Intelligence v2: conflict-safe revisions (3-way undo/restore, keep_manual/overwrite,
user scoping, linked study blocks), the rebalance API end to end (hidden calendars, prerequisite
ordering, buffers, churn, stale plans, concurrent applies, rate limit) and retention."""
import threading
from datetime import datetime, timedelta, timezone
from intel_common import check, summary, client, q, one, app, jdump
import db
import rebalance
import revisions
import intelligence

def utc(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

def ai_task(c, title="Essay draft", due="2030-01-10"):
    r = c.post("/planner/accept-proposal", json={"title": title, "subject": "English", "estimated_minutes": 90,
                                                 "priority": 2, "due_date": due})
    return r.get_json()["task_id"], r.get_json()["revision_id"]

def is_deleted(table, row_id):
    return one(f"SELECT is_deleted FROM {table} WHERE id = %s", row_id)["is_deleted"]

def soon(days):
    return (datetime.now(timezone.utc) + timedelta(days=days)).date().isoformat()


print("== undo / restore without manual edits")
c = client()
task_id, rev_id = ai_task(c)
chk = c.get(f"/api/intelligence/revisions/{rev_id}/check").get_json()
check("check: one change, no conflicts", chk["conflicts"] == [] and chk["changes"] == 1)
r = c.post(f"/api/intelligence/revisions/{rev_id}/undo", json={})
check("undo removes the AI-created task", r.status_code == 200 and is_deleted("planner_tasks", task_id) == 1)
revs = c.get("/api/intelligence/revisions").get_json()["revisions"]
check("history shows it undone", revs[0]["id"] == rev_id and revs[0]["status"] == "undone")
check("restore re-applies it", c.post(f"/api/intelligence/revisions/{rev_id}/restore", json={}).status_code == 200
      and is_deleted("planner_tasks", task_id) == 0)

print("== a manual edit after the AI change is a conflict, never silently overwritten")
task_id = c.post("/planner/add", json={"title": "Lab report", "estimated_minutes": 60, "priority": 2,
                                       "due_date": "2030-02-01"}).get_json()["task"]["id"]
with app.app_context():
    conn = db.get_db()
    rec = revisions.RevisionRecorder(conn, c.user_id, "rebalance", "AI moved deadline")
    before = rec.capture("task", task_id)
    conn.execute("UPDATE planner_tasks SET due_date = %s, estimated_minutes = %s WHERE id = %s", ("2030-01-25", 120, task_id))
    rec.updated("task", task_id, before)
    rev_id = rec.finish(); conn.commit()
item = one("SELECT * FROM ai_revision_items WHERE revision_id = %s", rev_id)
check("item stores both snapshots, checksums and updated_at",
      item["before_checksum"] and item["after_checksum"] and item["before_checksum"] != item["after_checksum"]
      and revisions.load_json(item["before_snapshot"])["due_date"] == "2030-02-01"
      and revisions.load_json(item["after_snapshot"])["estimated_minutes"] == 120 and item["entity_updated_at"])
c.post(f"/planner/update/{task_id}", json={"title": "Lab report (final)", "estimated_minutes": 120, "priority": 1,
                                           "due_date": "2030-01-25"})
r = c.post(f"/api/intelligence/revisions/{rev_id}/undo", json={})
body = r.get_json(); conflict = body["conflicts"][0]
check("undo -> 409 REVISION_CONFLICT", r.status_code == 409 and body["code"] == "REVISION_CONFLICT")
check("conflict lists changed fields, current and target, and both options",
      conflict["entity_id"] == task_id and {"title", "priority"} <= set(conflict["changed_fields"])
      and conflict["current"]["title"] == "Lab report (final)" and conflict["target"]["due_date"] == "2030-02-01"
      and conflict["options"] == ["keep_manual", "overwrite"])
check("nothing written", one("SELECT title, due_date FROM planner_tasks WHERE id = %s", task_id)
      == {"title": "Lab report (final)", "due_date": "2030-01-25"})
r = c.post(f"/api/intelligence/revisions/{rev_id}/undo", json={"resolutions": {str(conflict["item_id"]): "keep_manual"}})
check("keep_manual keeps the edit; revision partially undone", r.status_code == 200 and r.get_json()["kept_manual"] == 1
      and one("SELECT title FROM planner_tasks WHERE id = %s", task_id)["title"] == "Lab report (final)"
      and one("SELECT status FROM ai_revisions WHERE id = %s", rev_id)["status"] == "partially_undone")
task_id, rev_id = ai_task(c, "Read chapter 5")
c.post(f"/planner/update/{task_id}", json={"title": "Read chapter 5 + notes", "estimated_minutes": 45})
conflicts = c.post(f"/api/intelligence/revisions/{rev_id}/undo", json={}).get_json()["conflicts"]
r = c.post(f"/api/intelligence/revisions/{rev_id}/undo", json={"resolutions": {conflicts[0]["item_id"]: "overwrite"}})
check("overwrite applies the snapshot", r.status_code == 200 and r.get_json()["changed"] == 1
      and is_deleted("planner_tasks", task_id) == 1)
alice, bob = client(), client()
_t, rev_id = ai_task(alice)
check("revisions are user-scoped", bob.post(f"/api/intelligence/revisions/{rev_id}/undo", json={}).status_code == 404
      and bob.get(f"/api/intelligence/revisions/{rev_id}/check").status_code == 404)

print("== rebalance end to end: hidden calendars, prerequisites, buffers, churn")
c = client("America/New_York")
now = datetime.now(timezone.utc)
check("preferences saved", c.post("/api/intelligence/preferences", json={
    "work_start": "08:00", "work_end": "22:00", "buffer_minutes": 15, "block_minutes": 60,
    "max_daily_minutes": 300, "horizon_days": 5}).status_code == 200)
check("buffer below 10 min rejected", c.post("/api/intelligence/preferences", json={"buffer_minutes": 5}).status_code == 400)
a = c.post("/planner/add", json={"title": "Read", "estimated_minutes": 60, "due_date": soon(4)}).get_json()["task"]["id"]
b = c.post("/planner/add", json={"title": "Write", "estimated_minutes": 120, "due_date": soon(4), "priority": 1}).get_json()["task"]["id"]
c.post(f"/api/intelligence/tasks/{b}/dependencies", json={"depends_on": [a]})
start = (now + timedelta(days=1)).replace(hour=15, minute=0, second=0, microsecond=0)
user_event = one("INSERT INTO events (user_id, title, start_time, end_time, source) VALUES (%s, 'Soccer practice', %s, %s, 'calendar') RETURNING id",
                 c.user_id, utc(start), utc(start + timedelta(hours=2)))["id"]
cal = one("""INSERT INTO calendar_connections (user_id, provider, external_calendar_id, display_name, is_visible)
             VALUES (%s, 'ics', 'bdays', 'Birthdays', FALSE) RETURNING id""", c.user_id)["id"]
q("""INSERT INTO events (user_id, title, start_time, end_time, is_all_day, source, connection_id, provider, external_id)
     VALUES (%s, 'Busy week (hidden)', %s, %s, 1, 'ics', %s, 'ics', 'hidden-1')""",
  c.user_id, (now - timedelta(days=1)).date().isoformat(), (now + timedelta(days=10)).date().isoformat(), cal)
check("hidden calendar listed as hidden", [x["is_hidden"] for x in c.get("/api/intelligence/calendars").get_json()["calendars"] if x["id"] == cal] == [True])
r = c.post("/api/intelligence/rebalance", json={"time_budget_ms": 300})
plan = r.get_json(); rec = plan["options"][0]
check("preview 200 with metrics", r.status_code == 200 and plan["proposal_id"] and plan["best"] == "recommended"
      and plan["iterations"] > 0 and 0 <= plan["reward"] <= 1 and len(rec["day_metrics"]) == 5, jdump(plan))
check("internal fingerprint not exposed", "blocks_fingerprint" not in plan and "blocks_since" not in plan)
check("prerequisite ordering survives the pipeline", max(x["end"] for x in rec["blocks"] if x["task_id"] == a)
      <= min(x["start"] for x in rec["blocks"] if x["task_id"] == b))
r = c.post("/api/intelligence/rebalance/apply", json={"proposal_id": plan["proposal_id"]})
applied = r.get_json()
check("apply creates every block as one revision", r.status_code == 200 and applied["created"] == len(rec["blocks"])
      and applied["revision_id"], jdump(applied))
blocks = q("SELECT start_time, end_time FROM events WHERE user_id = %s AND source = 'ai' AND is_deleted = 0", c.user_id)
check("user's own event untouched", one("SELECT title, start_time, is_deleted FROM events WHERE id = %s", user_event)
      == {"title": "Soccer practice", "start_time": utc(start), "is_deleted": 0})
check("no block within 15 min of it", all(x["end_time"] <= utc(start - timedelta(minutes=15))
      or x["start_time"] >= utc(start + timedelta(hours=2, minutes=15)) for x in blocks))
m = q("SELECT mcts_iterations, reward_score FROM ai_request_metrics WHERE user_id = %s AND endpoint = 'rebalance'", c.user_id)
check("rebalance metric records iterations and reward", m and m[0]["mcts_iterations"] == plan["iterations"] and m[0]["reward_score"] is not None)
r2 = c.post("/api/intelligence/rebalance", json={"time_budget_ms": 300}).get_json()
applied2 = c.post("/api/intelligence/rebalance/apply", json={"proposal_id": r2["proposal_id"]}).get_json()
check("second rebalance keeps blocks (minimal churn)", applied2.get("kept", 0) >= 1, jdump(applied2))
chk = c.get(f"/api/intelligence/revisions/{applied['revision_id']}/check").get_json()
check("blocks run 2 moved are conflicts for undoing run 1", len(chk["conflicts"]) == applied2.get("moved", 0) + applied2.get("removed", 0))

print("== stale plans: calendar change, manual block edit, plan in the past")
c = client()
c.post("/planner/add", json={"title": "Essay", "estimated_minutes": 60, "due_date": soon(3)})
plan = c.post("/api/intelligence/rebalance", json={"time_budget_ms": 250}).get_json()
blk = plan["options"][0]["blocks"][0]
q("INSERT INTO events (user_id, title, start_time, end_time, source) VALUES (%s, 'Dentist', %s, %s, 'calendar')",
  c.user_id, blk["start_utc"], blk["end_utc"])
r = c.post("/api/intelligence/rebalance/apply", json={"proposal_id": plan["proposal_id"]})
check("new busy event -> 409 PLAN_STALE", r.status_code == 409 and r.get_json()["code"] == "PLAN_STALE")

c = client()
c.post("/planner/add", json={"title": "Essay", "estimated_minutes": 120, "due_date": soon(5)})
first = c.post("/api/intelligence/rebalance", json={"time_budget_ms": 250}).get_json()
c.post("/api/intelligence/rebalance/apply", json={"proposal_id": first["proposal_id"]})
plan = c.post("/api/intelligence/rebalance", json={"time_budget_ms": 250}).get_json()
mine = one("SELECT id, start_time, end_time FROM events WHERE user_id = %s AND source = 'ai' AND is_deleted = 0 ORDER BY id LIMIT 1", c.user_id)
q("UPDATE events SET start_time = %s, end_time = %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s",
  "2031-06-01 20:00:00", "2031-06-01 21:00:00", mine["id"])                   # the student drags a block
r = c.post("/api/intelligence/rebalance/apply", json={"proposal_id": plan["proposal_id"]})
check("block moved by hand after preview -> 409 PLAN_STALE", r.status_code == 409 and r.get_json()["code"] == "PLAN_STALE", jdump(r.get_json()))
check("...and the hand-moved block is untouched", one("SELECT start_time FROM events WHERE id = %s", mine["id"])["start_time"] == "2031-06-01 20:00:00")
check("...and the stale proposal can be retried after a fresh preview (not consumed)",
      one("SELECT consumed_at FROM ai_proposals WHERE id = %s", plan["proposal_id"])["consumed_at"] is None)

uid = client().user_id
tid = one("INSERT INTO planner_tasks (user_id, title) VALUES (%s, 'Old plan') RETURNING id", uid)["id"]
old = {"label": "Recommended", "blocks": [{"task_id": tid, "title": "Old plan", "chunk_index": 1, "chunk_count": 1,
       "start": "2026-01-01T10:00:00+00:00", "end": "2026-01-01T11:00:00+00:00",
       "start_utc": "2026-01-01 10:00:00", "end_utc": "2026-01-01 11:00:00"}]}
with app.app_context():
    conn = db.get_db()
    try:
        rebalance.apply_option(conn, uid, old); stale = None
    except rebalance.StalePlanError as exc:
        stale = str(exc)
    conn.rollback()
check("a plan whose blocks already started is stale", stale and "past" in stale, stale)

print("== two tabs applying two plans at once: one wins, no duplicate blocks")
c = client()
c.post("/planner/add", json={"title": "Project", "estimated_minutes": 180, "due_date": soon(6)})
p1 = c.post("/api/intelligence/rebalance", json={"time_budget_ms": 250}).get_json()
p2 = c.post("/api/intelligence/rebalance", json={"time_budget_ms": 250}).get_json()
results = {}
def apply(name, pid):
    from intel_common import Client
    results[name] = Client(c.user_id).post("/api/intelligence/rebalance/apply", json={"proposal_id": pid})
threads = [threading.Thread(target=apply, args=(n, p["proposal_id"])) for n, p in (("one", p1), ("two", p2))]
[t.start() for t in threads]; [t.join() for t in threads]
codes = sorted(r.status_code for r in results.values())
check("one apply succeeds, the other is stale", codes == [200, 409], codes)
live = one("SELECT COUNT(*) AS n FROM events WHERE user_id = %s AND source = 'ai' AND is_deleted = 0", c.user_id)["n"]
winner = next(r for r in results.values() if r.status_code == 200).get_json()
check("exactly the winning plan's blocks exist", live == winner["created"], (live, winner))

print("== undo removes linked study blocks; restore brings them back")
c = client()
task_id, rev_id = ai_task(c, "Biology essay", soon(5))
plan = c.post("/api/intelligence/rebalance", json={"time_budget_ms": 250}).get_json()
c.post("/api/intelligence/rebalance/apply", json={"proposal_id": plan["proposal_id"]})
linked = [r["id"] for r in q("SELECT id FROM events WHERE user_id = %s AND planner_task_id = %s AND is_deleted = 0", c.user_id, task_id)]
check("rebalance scheduled blocks for the AI task", len(linked) >= 1)
r = c.post(f"/api/intelligence/revisions/{rev_id}/undo", json={})
check("undo of the task also removes its future blocks", r.status_code == 200 and r.get_json()["linked_blocks_removed"] == len(linked)
      and all(is_deleted("events", e) == 1 for e in linked), jdump(r.get_json()))
hist = next(x for x in c.get("/api/intelligence/revisions").get_json()["revisions"] if x["id"] == rev_id)
check("history counts linked blocks separately from AI changes", hist["linked_blocks"] == len(linked)
      and hist["changes"] == [{"entity_type": "task", "action": "create", "n": 1}], jdump(hist))
r = c.post(f"/api/intelligence/revisions/{rev_id}/restore", json={})
check("restore brings back the task and its blocks", r.status_code == 200 and is_deleted("planner_tasks", task_id) == 0
      and all(is_deleted("events", e) == 0 for e in linked), jdump(r.get_json()))
r = c.post(f"/api/intelligence/revisions/{rev_id}/undo", json={})
check("a second undo removes them again (no new cascade rows)", r.status_code == 200
      and all(is_deleted("events", e) == 1 for e in linked)
      and one("SELECT COUNT(*) AS n FROM ai_revision_items WHERE revision_id = %s AND is_cascade", rev_id)["n"] == len(linked))

print("== focus velocity scales remaining work")
c = client()
done = c.post("/planner/add", json={"title": "Old task", "estimated_minutes": 60}).get_json()["task"]["id"]
c.post(f"/planner/toggle/{done}", json={})
for _ in range(3):
    q("""INSERT INTO focus_sessions (user_id, task_id, started_at, completed_at, duration_minutes, status)
         VALUES (%s, %s, %s, %s, 60, 'completed')""", c.user_id, done, "2099-01-01T10:00:00Z",
      datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
velocity = c.get("/api/intelligence/preferences").get_json()["velocity"]
check("one sample, ratio > 1 (180 actual vs 60 estimated, shrunk)", velocity["samples"] == 1 and velocity["ratio"] > 1.0)
c.post("/planner/add", json={"title": "New task", "estimated_minutes": 100, "due_date": soon(6)})
plan = c.post("/api/intelligence/rebalance", json={"time_budget_ms": 250}).get_json()
check("planned minutes scaled by velocity", sum(x["minutes"] for x in plan["options"][0]["blocks"]) >= round(100 * velocity["ratio"]) - 5)
r = client().post("/api/intelligence/rebalance", json={})
check("no tasks -> empty plan", r.status_code == 200 and r.get_json()["empty"] is True)

print("== rebalance rate limit and retention")
c = client()
c.post("/planner/add", json={"title": "Essay", "estimated_minutes": 60, "due_date": soon(3)})
q("""INSERT INTO ai_proposals (user_id, kind, payload) SELECT %s, 'rebalance', '{}'::jsonb FROM generate_series(1, %s)""",
  c.user_id, intelligence.REBALANCE_PER_MINUTE)
r = c.post("/api/intelligence/rebalance", json={"time_budget_ms": 250})
check(f"preview #{intelligence.REBALANCE_PER_MINUTE + 1} within a minute -> 429", r.status_code == 429 and r.get_json()["code"] == "RATE_LIMITED")
q("UPDATE ai_proposals SET created_at = now() - interval '3 days' WHERE user_id = %s", c.user_id)
r = c.post("/api/intelligence/rebalance", json={"time_budget_ms": 250})
check("old previews don't count, and are pruned on the next write", r.status_code == 200
      and one("SELECT COUNT(*) AS n FROM ai_proposals WHERE user_id = %s", c.user_id)["n"] == 1)
c = client()
q("INSERT INTO ai_revisions (user_id, kind, summary) SELECT %s, 'rebalance', 'old' FROM generate_series(1, %s)",
  c.user_id, revisions.REVISIONS_KEEP + 5)
ai_task(c, "Newest")
check(f"revisions pruned to the latest {revisions.REVISIONS_KEEP} per user",
      one("SELECT COUNT(*) AS n FROM ai_revisions WHERE user_id = %s", c.user_id)["n"] == revisions.REVISIONS_KEEP
      and c.get("/api/intelligence/revisions").get_json()["revisions"][0]["summary"].startswith("Syllabix AI added task"))

summary()

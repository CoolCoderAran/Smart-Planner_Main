"""Planner workspace over HTTP + PostgreSQL: the page + view model, quick-add (fields, recurrence,
prerequisites), deterministic and AI parsing (graceful without a key), drag-and-drop reorder,
recurrence on completion, inspector details (edges, est vs actual, placement reasons, rule traces),
rule insights, and that the original /planner routes still behave as before.

    cd <repo> && DATABASE_URL=postgresql://sp:sp@localhost/spdb timeout 60 python tests/intel_planner.py
Use a THROWAWAY database."""
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from intel_common import check, summary, client, one, q, jdump, ai_configured
import db
import planner_view

db.ensure_sql_migrations()
TODAY = datetime.now(timezone.utc).date()     # intel_common users are in UTC


def d(n):
    return (TODAY + timedelta(days=n)).isoformat()


def add(c, **kw):
    r = c.post("/planner/quick-add", json=kw)
    return r, (r.get_json() or {}).get("task", {})


print("== page + view model")
c = client()
r = c.raw.get("/planner")
html = r.get_data(as_text=True)
check("page renders the 3-pane workspace", r.status_code == 200 and 'id="planner-data"' in html and 'id="inspector"' in html
      and 'id="plInput"' in html and 'data-view="blocked"' in html and 'id="taskModal"' in html)
check("view tabs + sort/filter sit under the bar; the rail holds the context modules", 'role="tablist"' in html
      and 'id="plSort"' in html and 'id="plFilterMenu"' in html and all(f'data-mod="{m}"' in html for m in ("pulse", "courses", "rules"))
      and html.index('id="plBar"') < html.index('role="tablist"') < html.index('id="plRescue"'))
check("inspector starts closed and the header 'New task' button is gone", 'data-inspector-default="closed"' in html
      and ">New task<" not in html.split('id="taskModal"')[0])
check("legacy JSON route unchanged", set(c.get("/planner").get_json()) == {"tasks"})
view = c.get("/planner/view").get_json()
check("view model has days with load + capacity", len(view["days"]) == 7 and view["days"][0]["date"] == TODAY.isoformat()
      and view["days"][0]["capacity_minutes"] == view["max_daily_minutes"] and view["ai_configured"] is False)
check("view model carries the capacity-pulse budget", view["sustainable_source"] in ("learned", "default")
      and 0 < view["sustainable_daily_minutes"] <= 24 * 60, view.get("sustainable_daily_minutes"))

print("== quick-add")
r, a = add(c, title="Data cleaning", subject="Stats", priority=1, due_date=d(1), due_time="17:00", estimated_minutes=90)
check("structured fields saved", r.status_code == 201 and (a["priority"], a["due_date"], a["due_time"], a["estimated_minutes"], a["subject"])
      == (1, d(1), "17:00", 90, "Stats"), jdump(r.get_json()))
r, b = add(c, title="Write about today's results p1", depends_on=[a["id"]], recurrence="weekly:mon,wed", estimated_minutes=45)
check("title isn't re-parsed by the legacy shortcut parser", b["title"] == "Write about today's results p1" and b["priority"] == 2, b["title"])
check("recurrence stored with a first due date", b["recurrence"] == "weekly:mon,wed" and b["due_date"] >= TODAY.isoformat()
      and datetime.fromisoformat(b["due_date"]).weekday() in (0, 2))
check("prerequisite edge created", one("SELECT COUNT(*) AS n FROM task_dependencies WHERE task_id = %s AND depends_on_task_id = %s",
                                         b["id"], a["id"])["n"] == 1)
other = client()
_, foreign = add(other, title="Someone else's task")
check("another user's task can't be a prerequisite", add(c, title="x", depends_on=[foreign["id"]])[0].status_code == 404)
check("bad recurrence rejected", add(c, title="x", recurrence="every tuesday")[0].status_code == 400)
check("too many prerequisites rejected", add(c, title="x", depends_on=list(range(1, 20)))[0].status_code == 400)
check("empty title rejected", add(c, title="   ")[0].status_code == 400)
check("bad date rejected by the shared validator", add(c, title="x", due_date="2027-13-40")[0].status_code == 400)

print("== parsing")
p = c.post("/planner/parse", json={"text": 'Lab report fri 5pm p1 #stats 45m after "Data cleaning"'}).get_json()["parsed"]
check("server parse = planner_nlp, resolving the prerequisite by title", p["title"] == "Lab report" and p["priority"] == 1
      and p["estimated_minutes"] == 45 and p["subject"] == "Stats" and p["depends_on"] == [{"title": "Data cleaning", "id": a["id"]}], jdump(p))
r = c.post("/planner/parse/ai", json={"text": "add a two hour p1 physics lab draft due next thursday"})
check("AI parse without a key -> 503 that still carries the local parse", r.status_code == 503 and r.get_json()["code"] == "AI_NOT_CONFIGURED"
      and r.get_json()["parsed"]["title"] == "physics lab draft" and r.get_json()["parsed"]["priority"] == 1)


class Fake:
    def __init__(self, parsed=None, refusal=None):
        self.calls, self.parsed, self.refusal = [], parsed, refusal
        self.chat = SimpleNamespace(completions=SimpleNamespace(parse=self.parse))

    def parse(self, **kw):
        self.calls.append(kw)
        msg = SimpleNamespace(parsed=self.parsed, refusal=self.refusal)
        return SimpleNamespace(choices=[SimpleNamespace(message=msg)], model="gpt-test",
                               usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15))


wrong_date = (TODAY + timedelta(days=40)).isoformat()
fake = Fake(planner_view.ParsedTask(title="Physics lab draft", subject="physics", due_expression="tomorrow", due_date=wrong_date,
                                    due_time=None, estimated_minutes=120, priority=1, recurrence=None,
                                    depends_on_titles=["data cleaning"], notes=None))
with ai_configured(fake):
    r = c.post("/planner/parse/ai", json={"text": "Add a two-hour P1 physics lab draft due tomorrow after I finish data cleaning"})
body = r.get_json()
check("AI parse uses Structured Outputs with the ParsedTask schema", r.status_code == 200 and body["source"] == "ai"
      and fake.calls[0]["response_format"] is planner_view.ParsedTask)
check("deterministic resolver beats the model's date arithmetic", body["parsed"]["due_date"] == d(1), body["parsed"]["due_date"])
check("AI fields cleaned + prerequisite resolved", body["parsed"]["estimated_minutes"] == 120 and body["parsed"]["priority"] == 1
      and body["parsed"]["subject"] == "Physics" and body["parsed"]["depends_on"] == [{"title": "data cleaning", "id": a["id"]}])
check("prompt anchors today's date and lists the student's tasks", TODAY.isoformat() in fake.calls[0]["messages"][0]["content"]
      and "Data cleaning" in fake.calls[0]["messages"][0]["content"])
with ai_configured(Fake(refusal="I can't help with that.")):
    r = c.post("/planner/parse/ai", json={"text": "something odd"})
check("refusal -> 422 with the local parse as fallback", r.status_code == 422 and r.get_json()["parsed"]["title"] == "something odd")

print("== drag and drop")
_, t1 = add(c, title="One", priority=2)
_, t2 = add(c, title="Two", priority=2)
r = c.post("/planner/reorder", json={"ordered_ids": [t2["id"], t1["id"]], "moved_id": t2["id"], "priority": 1})
rows = {x["id"]: x for x in q("SELECT id, sort_order, priority FROM planner_tasks WHERE id = ANY(%s)", [t1["id"], t2["id"]])}
check("order saved and the moved task re-prioritised", r.status_code == 200 and rows[t2["id"]]["sort_order"] < rows[t1["id"]]["sort_order"]
      and rows[t2["id"]]["priority"] == 1 and rows[t1["id"]]["priority"] == 2)
r = c.post("/planner/reorder", json={"ordered_ids": [t1["id"]], "moved_id": t1["id"], "due_date": d(3)})
check("dropping on a day sets the due date (and a default time)", one("SELECT due_date, due_time FROM planner_tasks WHERE id = %s", t1["id"])
      == {"due_date": d(3), "due_time": "23:59"})
check("reorder of someone else's task -> 404", c.post("/planner/reorder", json={"ordered_ids": [foreign["id"]]}).status_code == 404)
check("invalid priority -> 400", c.post("/planner/reorder", json={"ordered_ids": [t1["id"]], "moved_id": t1["id"], "priority": 7}).status_code == 400)

print("== recurrence on completion")
c.post(f"/planner/toggle/{b['id']}")
spawned = q("SELECT due_date, completed FROM planner_tasks WHERE user_id = %s AND title = %s ORDER BY id", c.user_id, b["title"])
check("completing a recurring task adds the next occurrence", len(spawned) == 2 and spawned[1]["completed"] == 0
      and spawned[1]["due_date"] > b["due_date"] and datetime.fromisoformat(spawned[1]["due_date"]).weekday() in (0, 2), spawned)
c.post(f"/planner/toggle/{b['id']}")
c.post(f"/planner/toggle/{b['id']}")
check("re-completing doesn't duplicate it", one("SELECT COUNT(*) AS n FROM planner_tasks WHERE user_id = %s AND title = %s AND completed = 0",
                                                c.user_id, b["title"])["n"] == 1)
r = c.post(f"/planner/recurrence/{t2['id']}", json={"recurrence": "daily"})
check("recurrence can be set and cleared", r.status_code == 200 and c.post(f"/planner/recurrence/{t2['id']}", json={"recurrence": None}).status_code == 200
      and one("SELECT recurrence FROM planner_tasks WHERE id = %s", t2["id"])["recurrence"] is None)
check("other users can't change it", other.post(f"/planner/recurrence/{t2['id']}", json={"recurrence": "daily"}).status_code == 404)

print("== inspector details + rule insights")
c2 = client()
_, prereq = add(c2, title="Clean the dataset", subject="Stats", priority=1, due_date=d(1), estimated_minutes=60)
_, main = add(c2, title="Calc problem set", subject="Math", priority=2, due_date=d(2), estimated_minutes=100, depends_on=[prereq["id"]])
sub = c2.post("/planner/subtask/add", json={"parent_id": main["id"], "title": "Problems 1-5"}).get_json()["task"]
start = (datetime.now(timezone.utc) + timedelta(days=1)).replace(hour=14, minute=0, second=0, microsecond=0)
q("INSERT INTO events (user_id, title, start_time, end_time, source, planner_task_id) VALUES (%s, 'Study', %s, %s, 'ai', %s)",
  c2.user_id, start.strftime("%Y-%m-%d %H:%M:%S"), (start + timedelta(minutes=50)).strftime("%Y-%m-%d %H:%M:%S"), sub["id"])
q("INSERT INTO focus_sessions (user_id, task_id, duration_minutes, status, started_at) VALUES (%s, %s, 35, 'completed', now())", c2.user_id, sub["id"])
c2.post("/api/rules", json={"lisp_code": '(defrule no-late-math :hard "No math after 7 PM." (task slot) '
                                         '(not (and (string-equal (task-course task) "Math") (>= (slot-hour slot) 19.0))))'})
c2.post("/api/rules", json={"lisp_code": '(defrule early-math :soft (task slot) (if (and (string-equal (task-course task) "Math") (< (slot-hour slot) 15)) 20 0))'})
det = c2.get(f"/planner/task/{main['id']}/details").get_json()
check("edges: blocked by the open prerequisite", [x["title"] for x in det["row"]["blocked_by"]] == ["Clean the dataset"])
check("subtasks, est vs actual (incl. subtasks) and the focus link", det["task"]["subtasks"][0]["title"] == "Problems 1-5"
      and det["row"]["actual_minutes"] == 35 and det["focus_sessions"] == 1 and det["focus_url"] == f"/focus?task_id={main['id']}")
block = det["blocks"][0] if det["blocks"] else {}
check("study block shown with its placement reasons", block.get("task_id") == sub["id"]
      and any("before the deadline" in x for x in block["reasons"])
      and any("Rule `early-math` +20" in x for x in block["reasons"])
      and any("Respects rule `no-late-math`" in x for x in block["reasons"]), jdump(det["blocks"]))
names = {(f["rule"], f["kind"]) for f in det["rules"]}
check("rule traces for the task family", ("no-late-math", "hard") in names and ("early-math", "soft") in names
      and any(f.get("blocked") and f["message"].startswith("Blocked by rule `no-late-math`") for f in det["rules"]), jdump(det["rules"]))
ins = c2.get("/planner/insights/rules").get_json()
check("insights list the active rules", {r_["name"] for r_ in ins["rules"]} == {"no-late-math", "early-math"})
check("findings on a subtask roll up to its top-level row", str(main["id"]) in ins["tasks"]
      and all(f["task_id"] == sub["id"] for f in ins["tasks"][str(main["id"])])
      and str(prereq["id"]) not in ins["tasks"], jdump(ins["tasks"]))
view = c2.get("/planner/view").get_json()
row = next(t for t in view["tasks"] if t["id"] == main["id"])
check("view model: ring, slot chip, lock", (row["subtask_done"], row["subtask_total"]) == (0, 1) and row["next_block"]
      and row["next_block"]["label"] and row["blocked_by"][0]["id"] == prereq["id"])
check("view model: daily load bar for the block's day", sum(x["scheduled_minutes"] for x in view["days"]) == 50)
check("no rules -> empty insights", client().get("/planner/insights/rules").get_json() == {"rules": [], "tasks": {}, "warnings": []})
check("details of someone else's task -> 404", other.get(f"/planner/task/{main['id']}/details").status_code == 404)

summary()

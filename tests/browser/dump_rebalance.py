"""Record a real Rebalance Week round trip for tests/browser/dashboard_rebalance.test.js: the dashboard
before, the real /api/intelligence/rebalance preview and /apply responses, and the dashboard after.
Needs PostgreSQL:  DATABASE_URL=... python tests/browser/dump_rebalance.py"""
import os, sys, json
from datetime import date, timedelta
HERE = os.path.dirname(os.path.abspath(__file__)); OUT = os.path.join(HERE, ".out"); os.makedirs(OUT, exist_ok=True)
os.environ.setdefault("DATABASE_URL", "postgresql://sp:sp@localhost/spdb")
os.environ.update(SECRET_KEY="t", EMAIL_SEND_SYNC="1", CALENDAR_SYNC_INLINE="1")
sys.path.insert(0, os.path.join(HERE, "..", "..", "backend"))
import app as appmod, db
a = appmod.app
with a.app_context():
    db.init_db(); db.ensure_onboarding_schema(); db.ensure_calendar_schema(); db.ensure_intelligence_schema()

def sql(q, *args):
    with db.get_pool().connection() as cn:
        cur = cn.execute(q, args or None)
        return cur.fetchall() if cur.description else []

sql("DELETE FROM users WHERE email LIKE '%@rebal.test'")
uid = sql("INSERT INTO users (username, email, password_hash, timezone, onboarding_completed) "
          "VALUES ('rebal_dom', 'a@rebal.test', 'x', 'UTC', TRUE) RETURNING id")[0]["id"]
for title, days, minutes in [("Essay draft", 3, 120), ("Problem set 5", 2, 90), ("Lab report", 5, 60)]:
    sql("INSERT INTO planner_tasks (user_id, title, due_date, estimated_minutes, priority) VALUES (%s, %s, %s, %s, 1)",
        uid, title, (date.today() + timedelta(days=days)).isoformat(), minutes)

c = a.test_client()
with c.session_transaction() as s:
    s.update(user_id=uid, username="rebal_dom", sv=0, csrf_token="dom-csrf")
H = {"X-CSRF-Token": "dom-csrf", "X-Requested-With": "XMLHttpRequest"}
write = lambda name, text: open(os.path.join(OUT, name), "w").write(text)

write("rebal_before.html", c.get("/dashboard").get_data(as_text=True))
preview = c.post("/api/intelligence/rebalance", json={"horizon_days": 7}, headers=H).get_json()
applied = c.post("/api/intelligence/rebalance/apply", headers=H,
                 json={"proposal_id": preview["proposal_id"], "option": preview["best"]}).get_json()
write("rebal_after.html", c.get("/dashboard").get_data(as_text=True))
write("rebal_api.json", json.dumps({"preview": preview, "apply": applied}, default=str))
sql("DELETE FROM users WHERE email LIKE '%@rebal.test'")
db.close_pool()
print("rebalance pages written to", OUT, "-", applied.get("summary"))

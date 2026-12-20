"""Render the real /calendar page + real API payloads for tests/browser/calendar.test.js.
    DATABASE_URL=... python tests/browser/dump_calendar.py   (throwaway DB)"""
import json, os, sys
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
HERE = os.path.dirname(os.path.abspath(__file__)); OUT = os.path.join(HERE, ".out"); os.makedirs(OUT, exist_ok=True)
os.environ.setdefault("DATABASE_URL", "postgresql://sp:sp@localhost/spdb")
os.environ.update(SECRET_KEY="t", OPENAI_API_KEY="x", CALENDAR_SYNC_INLINE="1", EMAIL_SEND_SYNC="1", APP_BASE_URL="https://sp.example.com")
os.environ.pop("MS_CLIENT_ID", None); os.environ.pop("GOOGLE_CLIENT_ID", None)
sys.path.insert(0, os.path.join(HERE, "..", "..", "backend"))
import app as appmod, db, calendar_engine as eng
a = appmod.app
TZ = ZoneInfo("America/New_York")
with a.app_context(): db.init_db(); db.ensure_onboarding_schema(); db.ensure_calendar_schema()
def q(sql, *p):
    with db.get_pool().connection() as c:
        cur = c.execute(sql, p or None); return cur.fetchall() if cur.description else []
q("DELETE FROM users WHERE email='cal@dom.test'")
uid = q("INSERT INTO users (username,email,password_hash,timezone,onboarding_completed,email_verified) VALUES ('caluser','cal@dom.test','x','America/New_York',TRUE,TRUE) RETURNING id")[0]["id"]
now = datetime.now(TZ); today = now.replace(hour=0, minute=0, second=0, microsecond=0)
def utc(dt): return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
def at(day_off, h, m=0): return today + timedelta(days=day_off, hours=h, minutes=m)
conns = {}
with a.app_context():
    cn = db.get_db()
    conns["google"] = eng.create_connection(cn, uid, "google", "primary", display_name="Google Calendar", account_label="stu@gmail.com", access_token="a", refresh_token="b", expires_in=3600, scope="x", can_write=True)
    conns["apple"] = eng.create_connection(cn, uid, "apple", "https://p01/cal/home/", display_name="iCloud Home", account_label="me@icloud.com", credentials={"username": "me@icloud.com", "password": "pw"}, can_write=True)
    conns["ics"] = eng.create_connection(cn, uid, "ics", "feed1", display_name="Canvas", source_url="https://canvas.example/f.ics")
q("UPDATE calendar_connections SET last_synced_at=(now() at time zone 'utc') - interval '2 minutes' WHERE id=%s", conns["google"])
q("UPDATE calendar_connections SET status='error', last_error='iCloud is busy right now. We will retry shortly.' WHERE id=%s", conns["apple"])
q("UPDATE calendar_connections SET last_synced_at=(now() at time zone 'utc') - interval '3 hours' WHERE id=%s", conns["ics"])
def ev(title, start, end, **kw):
    cols = dict(user_id=uid, title=title, start_time=utc(start) if hasattr(start, "hour") else start, end_time=utc(end) if hasattr(end, "hour") else end, is_all_day=0, source="calendar", provider="local", sync_status="local", is_sample=False, connection_id=None, external_id=None, location="", description="", conflict_note=None, sync_error=None)
    cols.update(kw)
    keys = ", ".join(cols); ph = ", ".join(["%s"] * len(cols))
    return q(f"INSERT INTO events ({keys}) VALUES ({ph}) RETURNING id", *cols.values())[0]["id"]
ids = {}
ids["local"] = ev("Study group", at(0, 14), at(0, 15), location="Library", description="Chem ch. 7")
ids["a"] = ev("Overlap A", at(1, 10), at(1, 12)); ids["b"] = ev("Overlap B", at(1, 11), at(1, 13))
ids["google"] = ev("Google dentist", at(0, 9), at(0, 10), source="google", provider="google", connection_id=conns["google"], external_id="g1", sync_status="synced")
ids["ics"] = ev("Essay due (Canvas)", at(2, 9), at(2, 10), source="ics", provider="ics", connection_id=conns["ics"], external_id="c1", sync_status="synced")
ids["sample"] = ev("AP Chemistry (class)", at(0, 11), at(0, 11, 50), is_sample=True, location="Rm 12")
ids["conflict"] = ev("Moved lab", at(3, 15), at(3, 16), source="google", provider="google", connection_id=conns["google"], external_id="g2", sync_status="conflict", conflict_note="A newer change on Google Calendar replaced your unsynced edit.")
ids["pending"] = ev("Queued session", at(3, 9), at(3, 10), sync_status="pending")
ids["allday"] = ev("Reading week", (today + timedelta(days=4)).strftime("%Y-%m-%d"), (today + timedelta(days=5)).strftime("%Y-%m-%d"), is_all_day=1)
ids["xss"] = ev("<img src=x onerror=window.__xss=1>", at(4, 13), at(4, 14))
tid = q("INSERT INTO planner_tasks (user_id,title,due_date,due_time,estimated_minutes,priority,subject,completed,is_deleted) VALUES (%s,'Lab report',%s,'17:00',60,1,'Chem',0,0) RETURNING id", uid, today.strftime("%Y-%m-%d"))[0]["id"]
cl = a.test_client()
with cl.session_transaction() as s: s.update(user_id=uid, username="caluser", sv=0, csrf_token="T")
html = cl.get("/calendar").get_data(as_text=True)
# Opening the calendar background-refreshes STALE connections (by design). Absorb that here, then put the
# fixture rows back, so the browser tests start from the exact states we seeded.
cl.get("/api/calendar/connections")
q("UPDATE calendar_connections SET status='connected', last_error=NULL, last_synced_at=(now() at time zone 'utc') - interval '3 hours' WHERE id=%s", conns["ics"])
q("UPDATE calendar_connections SET status='connected', last_error=NULL, last_synced_at=(now() at time zone 'utc') - interval '2 minutes' WHERE id=%s", conns["google"])
q("UPDATE calendar_connections SET status='error', last_error='iCloud is busy right now. We will retry shortly.' WHERE id=%s", conns["apple"])
start = (today - timedelta(days=40)).astimezone(timezone.utc).isoformat(); end = (today + timedelta(days=60)).astimezone(timezone.utc).isoformat()
api = {
    "feed": cl.get(f"/api/calendar/feed?start={start}&end={end}").get_json(),
    "connections": cl.get("/api/calendar/connections").get_json(),
    "stats": cl.get("/api/calendar/stats").get_json(),
    "subscription": cl.get("/api/calendar/subscription").get_json(),
    "ids": {**ids, "task": tid, **{"conn_" + k: v for k, v in conns.items()}},
    "today": today.strftime("%Y-%m-%d"),
}
json.dump(api, open(os.path.join(OUT, "cal_api.json"), "w"), default=str)
open(os.path.join(OUT, "cal_page.html"), "w").write(html)
q("DELETE FROM users WHERE email='cal@dom.test'")
print("calendar fixtures written:", len(html), "bytes html;", len(api["feed"]["feed"]), "feed items")



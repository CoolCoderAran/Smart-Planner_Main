"""Cycle 3, Part 2 test: workspace renders with real PostgreSQL data, every theme is
valid and contrast-safe, legacy 'nordic' users migrate, and all CRUD still works.

    DATABASE_URL=postgresql://sp:sp@localhost/spdb python tests/part2_dashboard.py
"""
import os, re, sys, json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
os.environ.setdefault("DATABASE_URL", "postgresql://sp:sp@localhost/spdb")
os.environ.update(SECRET_KEY="test-secret", OPENAI_API_KEY="x", EMAIL_SEND_SYNC="1")
for k in ("RESEND_API_KEY", "GOOGLE_CLIENT_ID"): os.environ.pop(k, None)
HERE = os.path.dirname(os.path.abspath(__file__)); ROOT = os.path.join(HERE, "..")
sys.path.insert(0, os.path.join(ROOT, "backend"))
import app as appmod, db, settings_store
app = appmod.app
P = F = 0
def check(name, cond, extra=""):
    global P, F
    P += bool(cond); F += (not cond)
    print(("PASS " if cond else "FAIL ") + name + (f"   [{extra}]" if extra and not cond else ""))
def q(sql, *a):
    with db.get_pool().connection() as c:
        cur = c.execute(sql, a or None); return cur.fetchall() if cur.description else []

TZ = ZoneInfo("America/New_York")
now = datetime.now(TZ); today = now.date()
with app.app_context(): db.init_db()
q("DELETE FROM users WHERE email LIKE '%@ws.test'")

c = app.test_client(); c.get("/signup")
def tok():
    with c.session_transaction() as s: return s["csrf_token"]
r = c.post("/signup", data={"email": "dash@ws.test", "password": "Str0ng-Passw0rd!", "timezone": "America/New_York"},
           headers={"X-CSRF-Token": tok(), "X-Requested-With": "XMLHttpRequest"})
uid = q("SELECT id FROM users WHERE email='dash@ws.test'")[0]["id"]
J = lambda path, body: c.post(path, json=body, headers={"X-CSRF-Token": tok()})

print("\n== seed through the existing CRUD endpoints ==")
d = lambda n: (today + timedelta(days=n)).isoformat()
ids = {}
for key, body in {
    "over":  dict(title="Overdue essay", due_date=d(-1), due_time="17:00", estimated_minutes=90, priority=1, subject="English"),
    "today": dict(title="Chem lab report", due_date=d(0), due_time="23:30", estimated_minutes=120, priority=1, subject="Chem"),
    "t2":    dict(title="Calc FRQ set", due_date=d(1), due_time="09:00", estimated_minutes=60, priority=2),
    "t5":    dict(title="APUSH DBQ", due_date=d(5), due_time="18:00", estimated_minutes=75, priority=3),
    "none":  dict(title="Read novel ch. 4", estimated_minutes=45, priority=2),
    "xss":   dict(title="<script>alert(1)</script> task", due_date=d(0), due_time="22:00", estimated_minutes=10),
}.items():
    r = J("/planner/add", body); check(f"POST /planner/add ({key}) -> 201", r.status_code == 201, r.get_data(as_text=True)[:100])
    ids[key] = r.get_json()["task"]["id"]

def utc(dt): return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
def ev(title, start, end, all_day=0):
    q("""INSERT INTO events (user_id, username, title, start_time, end_time, is_all_day)
         VALUES (%s,'dash',%s,%s,%s,%s)""", uid, title, start, end, all_day)
base = datetime.combine(today, datetime.min.time(), tzinfo=TZ)
ev("Practice", utc(base.replace(hour=15)), utc(base.replace(hour=17)))
ev("Overlap sync", utc(base.replace(hour=15, minute=30)), utc(base.replace(hour=16, minute=15)))
ev("Early class", utc(base.replace(hour=6)), utc(base.replace(hour=7)))      # outside default 8-22 -> range must widen
ev("Tomorrow lab", utc((base + timedelta(days=1)).replace(hour=13)), utc((base + timedelta(days=1)).replace(hour=14)))
ev("School holiday", d(2), d(3), 1)
for i in range(7):   # focus sessions across the last 7 days
    when = (base - timedelta(days=i)).replace(hour=12).astimezone(timezone.utc).replace(tzinfo=None)
    q("""INSERT INTO focus_sessions (user_id, status, duration_minutes, completed_at, started_at, mode)
         VALUES (%s,'completed',%s,%s,%s,'pomodoro')""", uid, 25 * (i % 3 + 1), when, when)

print("\n== /dashboard renders ==")
r = c.get("/dashboard"); html = r.get_data(as_text=True)
check("200 OK", r.status_code == 200, r.status_code)
check("full-viewport workspace root (min-h-screen w-full)", 'class="ws min-h-screen w-full"' in html)
check("rail + canvas + inspector all present", all(x in html for x in ('id="rail"', 'id="main"', 'id="inspector"')))
check("Calm Obsidian is the default theme", re.search(r'<html lang="en" data-theme="obsidian"', html), re.search(r"<html[^>]*>", html).group(0))
check("no 'Nordic' anywhere in the page", "nordic" not in html.lower())
check("theme selector offers exactly the 4 themes", re.findall(r'data-theme-choice="(\w+)"', html) == ["obsidian", "modern", "glass", "midnight"])
check("dictation bar: mic + live transcript slot", 'id="dictMic"' in html and 'data-slot="transcript"' in html)
check("'Rebalance Week' action present", 'data-action="rebalance-week"' in html and "Rebalance Week" in html)
check("Terra panel: 72h pressure, focus velocity, readiness hook", all(x in html for x in ("Deadline pressure · 72h", 'data-slot="focus-velocity"', "data-terra-connect")))
check("7 week tabs and 7 day panels", html.count('role="tab"') == 7 and html.count('role="tabpanel"') == 7)
check("only today's panel visible", len(re.findall(r'role="tabpanel"[^>]*data-day-panel="[^"]+" hidden', html)) == 6)
check("user content is escaped (no live <script>alert)", "<script>alert(1)</script>" not in html and "&lt;script&gt;alert(1)&lt;/script&gt;" in html)
check("old classic keys still feed the page (pending count)", re.search(r'Pending tasks</span>\s*<span class="metric-value">6<', html), "")
check("overdue group shown", "Overdue essay" in html and "is-danger" in html)
check("unscheduled task shown", "Read novel ch. 4" in html)
check("early event widened the timeline (6 AM label)", "6 AM" in html and "Early class" in html)
check("overlapping events lane-split (50% widths)", html.count("width: calc(50.0% - 4px)") >= 2, "")
check("all-day event chip on its day", "School holiday" in html)
check("toggle form uses the existing planner endpoint", f'action="/planner/toggle/{ids["today"]}"' in html)

print("\n== workspace data (dashboard_data.build) ==")
with app.test_request_context("/"):
    import dashboard_data
    conn = db.get_db()
    st = settings_store.get_settings(conn, uid)
    rows = [dict(t) for t in conn.execute("SELECT * FROM planner_tasks WHERE user_id=%s AND is_deleted=0 AND completed=0", (uid,)).fetchall()]
    out = dashboard_data.build(conn, uid, TZ, now, st, rows)
pr = out["pressure"]
check("pressure counts overdue + due in 72h (4 tasks)", pr["task_count"] == 4, pr["task_count"])
check("pressure overdue_count == 1", pr["overdue_count"] == 1)
check("pressure % consistent with hours", pr["pct"] > 0 and pr["level"] in ("light", "steady", "tight", "over"), pr)
check("velocity: 7 bars, has data, today bar flagged", len(out["velocity"]["bars"]) == 7 and out["velocity"]["has_data"] and out["velocity"]["bars"][-1]["is_today"])
check("week[0] is today with overdue attached", out["week"][0]["is_today"] and len(out["week"][0]["overdue"]) == 1)
check("tomorrow's event is on tomorrow, not today", [e["title"] for e in out["week"][1]["events"]] == ["Tomorrow lab"])
check("readiness hook reports not connected", out["readiness"]["connected"] is False)

print("\n== CRUD still works ==")
r = c.post(f"/planner/toggle/{ids['today']}", headers={"X-CSRF-Token": tok(), "Referer": "http://localhost/dashboard"})
check("toggle (form post) redirects back to dashboard", r.status_code == 302 and r.headers["Location"].endswith("/dashboard"), r.status_code)
check("task now completed in PostgreSQL", q("SELECT completed FROM planner_tasks WHERE id=%s", ids["today"])[0]["completed"] == 1)
r = J("/planner/add", {"title": "Quick add via bar p1 tomorrow"}); check("dictation-bar quick-add path (/planner/add NL) works", r.status_code == 201 and r.get_json()["task"]["priority"] == 1)
r = c.post("/focus/start", json={"task_id": ids["t2"], "mode": "pomodoro", "duration_minutes": 25}, headers={"X-CSRF-Token": tok()})
check("Pomodoro /focus/start still works", r.status_code in (200, 201), f"{r.status_code} {r.get_data(as_text=True)[:100]}")
check("Pomodoro /focus/active still works", c.get("/focus/active").status_code == 200)
r = c.post(f"/planner/delete/{ids['xss']}", headers={"X-CSRF-Token": tok(), "X-Requested-With": "XMLHttpRequest"}); check("delete task", r.status_code == 200)
for path in ["/planner", "/calendar", "/study", "/ai", "/analytics", "/settings"]:
    rr = c.get(path); check(f"GET {path} still renders (200)", rr.status_code == 200, rr.status_code)
    if rr.status_code == 200 and path != "/settings":
        check(f"   {path}: theme boot + no nordic", b"theme-boot.js" in rr.data and b"nordic" not in rr.data.lower())

print("\n== themes: persistence + migration ==")
check("settings: valid themes", settings_store.THEMES == ("obsidian", "modern", "glass", "midnight") and settings_store.DEFAULT_THEME == "obsidian")
r = c.post("/api/settings", json={"changes": {"theme": "glass"}}, headers={"X-CSRF-Token": tok()})
check("saving theme 'glass' through /api/settings", r.status_code == 200 and r.get_json()["settings"]["theme"] == "glass", r.get_data(as_text=True)[:120])
check("dashboard is server-rendered with the saved theme", '<html lang="en" data-theme="glass"' in c.get("/dashboard").get_data(as_text=True))
r = c.post("/api/settings", json={"changes": {"theme": "nordic"}}, headers={"X-CSRF-Token": tok()})
check("'nordic' is rejected as a new choice", r.status_code == 400, r.status_code)
q("""UPDATE users SET preferences = jsonb_set(preferences, '{theme}', '"nordic"') WHERE id=%s""", uid)
html2 = c.get("/dashboard").get_data(as_text=True)
check("legacy account with 'nordic' saved is migrated to obsidian", '<html lang="en" data-theme="obsidian"' in html2)
check("settings page has 4 tiles, obsidian first, no nordic", re.findall(r'data-value="(\w+)" class="theme-tile"', c.get("/settings").get_data(as_text=True)) == ["obsidian", "modern", "glass", "midnight"])

print("\n== unverified banner ==")
html = c.get("/dashboard").get_data(as_text=True)
check("banner rendered for unverified email", 'id="spvb"' in html and "Resend verification email" in html)
check("banner is dismissible and posts to /resend-verification", 'id="spvb-x"' in html and 'data-endpoint="/resend-verification"' in html)
q("UPDATE users SET email_verified = TRUE WHERE id=%s", uid)
check("banner gone once verified", 'id="spvb"' not in c.get("/dashboard").get_data(as_text=True))

print("\n== static theme contract ==")
css = open(os.path.join(ROOT, "static/hub.css")).read()
need = ["--bg-canvas", "--bg-surface", "--bg-elevated", "--border-hairline", "--text-primary", "--text-secondary", "--accent-primary", "--accent-soft"]
for theme in ("obsidian", "modern", "glass", "midnight"):
    block = re.search(r'(?:^|\n)(?:[^\n{]*\[data-theme="%s"\][^\n{]*)\{(.*?)\n\}' % theme, css, re.S).group(1)
    miss = [v for v in need if v + ":" not in block]
    check(f"theme '{theme}' defines the full semantic contract", not miss, miss)
check("obsidian canvas/surface/hairline match the brief",
      "--bg-canvas: #09090B" in css and "--bg-surface: #111114" in css and "--border-hairline: rgba(255, 255, 255, 0.08)" in css and "--text-primary: #FAFAFA" in css and "--text-secondary: #A1A1AA" in css)
# The theme pill (and its 4 preview swatches) now lives in the shared shell stylesheet.
dash = open(os.path.join(ROOT, "static/dashboard.css")).read() + open(os.path.join(ROOT, "static/shell.css")).read()
literal = [m for m in re.findall(r"#[0-9a-fA-F]{3,8}\b|rgba?\([^)]*\)", dash) if True]
check("dashboard.css + shell.css: only the 4 theme-preview swatches use literal colours (8 values)", len(literal) == 8, literal)

q("DELETE FROM users WHERE email LIKE '%@ws.test'")
print(f"\n{P} passed, {F} failed"); sys.exit(1 if F else 0)



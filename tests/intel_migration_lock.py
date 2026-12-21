"""Regression: the lazy Intelligence v2 migration (db.ensure_intelligence_schema) follows the same
lock-safe pattern as the auth/onboarding/calendar migrations: a catalog-only fast path that
takes no table locks, and a lock_timeout so a contended ALTER gives up fast instead of hanging
the request, then applies on the next request without losing rows.

Each scenario runs in a fresh process with a hard timeout:
    timeout 90 python tests/intel_migration_lock.py
Uses a THROWAWAY database: it drops and re-adds the additive column planner_tasks.origin.
"""
import os, subprocess, sys, textwrap
HERE = os.path.dirname(os.path.abspath(__file__))
ENV = dict(os.environ, DATABASE_URL=os.environ.get("DATABASE_URL", "postgresql://sp:sp@localhost/spdb"),
           SECRET_KEY="t", EMAIL_SEND_SYNC="1")
ENV.pop("OPENAI_API_KEY", None)
P = F = 0
def check(name, cond, extra=""):
    global P, F
    P += bool(cond); F += (not cond)
    print(("PASS " if cond else "FAIL ") + name + (f"   [{extra}]" if extra else ""))

PRELUDE = f"""
import sys, time
sys.path.insert(0, {os.path.join(HERE, '..', 'backend')!r})
import atexit, db, app as appmod
atexit.register(db.close_pool)          # otherwise each process waits ~20 s for pool threads at exit
a = appmod.app
def user():
    with db.get_pool().connection() as c:
        c.execute("DELETE FROM users WHERE email = 'lock@intel.test'")
        return c.execute("INSERT INTO users (username,email,password_hash,timezone,onboarding_completed,email_verified) VALUES ('intel_lock','lock@intel.test','x','UTC',TRUE,TRUE) RETURNING id").fetchone()["id"]
def client(uid):
    cl = a.test_client()
    with cl.session_transaction() as s: s.update(user_id=uid, username="intel_lock", sv=0, csrf_token="T")
    return cl
"""
def run(body, timeout=25):
    try:
        r = subprocess.run([sys.executable, "-c", PRELUDE + textwrap.dedent(body)], env=ENV, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout + r.stderr[-300:]
    except subprocess.TimeoutExpired:
        return 124, "TIMEOUT (hung)"

rc, _ = run("with a.app_context(): db.init_db()"); check("database initialised", rc == 0)

rc, out = run("""
    uid = user(); cl = client(uid)                # no schema flag warmed in this process
    t = time.time(); r = cl.get("/ai")
    print("status", r.status_code, "secs", round(time.time() - t, 2), "ready", db._intelligence_schema_ready)
""")
check("fresh process, first request = logged-in GET /ai completes and marks the schema ready",
      rc == 0 and "status 200" in out and "ready True" in out, out[-200:])

rc, out = run("""
    with a.app_context():
        conn = db.get_db(); conn.execute("SELECT 1 FROM planner_tasks LIMIT 1")   # request holds ACCESS SHARE
        db._intelligence_schema_ready = False
        t = time.time(); db.ensure_intelligence_schema()
        print("steady secs", round(time.time() - t, 2), "ready", db._intelligence_schema_ready)
        conn.rollback()
""")
check("steady state is lock-free (catalog fast path) even while the request holds a lock",
      rc == 0 and "ready True" in out and float(out.split("steady secs")[1].split()[0]) < 1.0, out[-200:])

rc, out = run("""
    uid = user()
    with db.get_pool().connection() as c:
        tid = c.execute("INSERT INTO planner_tasks (user_id, title) VALUES (%s, 'keep me') RETURNING id", (uid,)).fetchone()["id"]
        c.execute("ALTER TABLE planner_tasks DROP COLUMN IF EXISTS origin")
    db._intelligence_schema_ready = False
    with a.app_context():
        conn = db.get_db(); conn.execute("SELECT 1 FROM planner_tasks LIMIT 1")   # the request now holds a lock
        t = time.time(); db.ensure_intelligence_schema()
        print("gave up after", round(time.time() - t, 1), "ready", db._intelligence_schema_ready)
        conn.rollback()
    db.ensure_intelligence_schema()
    with db.get_pool().connection() as c:
        row = c.execute("SELECT title, origin FROM planner_tasks WHERE id = %s", (tid,)).fetchone()
    print("retry ready", db._intelligence_schema_ready, "row", row["title"], row["origin"])
""", timeout=40)
check("contended migration fails fast (lock_timeout) instead of hanging",
      rc == 0 and "ready False" in out and float(out.split("gave up after")[1].split()[0]) < 9, out[-200:])
check("   ...then applies on retry and keeps existing rows (default 'manual')",
      "retry ready True row keep me manual" in out, out[-200:])

run("with a.app_context(): db.init_db()")
run("""
with db.get_pool().connection() as c: c.execute("DELETE FROM users WHERE email = 'lock@intel.test'")
""")
print(f"\n{P} passed, {F} failed"); sys.exit(1 if F else 0)

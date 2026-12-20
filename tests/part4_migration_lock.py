"""Regression: the lazy Cycle 4 migration must never deadlock against the request that
triggers it. Each scenario runs in a FRESH process (the 'schema ready' flag is per-process)
with a hard timeout, against a real PostgreSQL.

    DATABASE_URL=postgresql://sp:sp@localhost/spdb python tests/part4_migration_lock.py
(use a THROWAWAY database)
"""
import os, subprocess, sys, textwrap
HERE = os.path.dirname(os.path.abspath(__file__))
ENV = dict(os.environ, DATABASE_URL=os.environ.get("DATABASE_URL", "postgresql://sp:sp@localhost/spdb"),
           SECRET_KEY="t", OPENAI_API_KEY="x", EMAIL_SEND_SYNC="1")
P = F = 0
def check(name, cond, extra=""):
    global P, F
    P += bool(cond); F += (not cond)
    print(("PASS " if cond else "FAIL ") + name + (f"   [{extra}]" if extra and not cond else ""))

PRELUDE = f"""
import os, sys, time, threading
sys.path.insert(0, {os.path.join(HERE, '..', 'backend')!r})
import db, app as appmod
a = appmod.app
def strip_columns():
    with db.get_pool().connection() as c:
        for col in ("onboarding_completed", "study_mode", "has_sample_data"): c.execute(f"ALTER TABLE users DROP COLUMN IF EXISTS {{col}}")
        for t in ("planner_tasks", "events", "focus_sessions"): c.execute(f"ALTER TABLE {{t}} DROP COLUMN IF EXISTS is_sample")
        c.execute("DELETE FROM users WHERE email LIKE '%@lock.test'")
        c.execute("INSERT INTO users (username,email,password_hash) VALUES ('lockold','old@lock.test','x')")
"""
def run(body, timeout=45):
    try:
        r = subprocess.run([sys.executable, "-c", PRELUDE + textwrap.dedent(body)], env=ENV, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout
    except subprocess.TimeoutExpired:
        return 124, "TIMEOUT (hung)"

# 0. make sure the DB is initialised, in its own process
run("with a.app_context(): db.init_db()")

print("\n== steady state: schema already migrated, request holds a table lock ==")
rc, out = run("""
    with a.app_context():
        db.init_db()
    db._onboarding_schema_ready = False
    with a.app_context():
        conn = db.get_db(); conn.execute("SELECT 1 FROM users LIMIT 1")   # request now holds ACCESS SHARE on users
        t0 = time.time(); db.ensure_onboarding_schema()
        print("elapsed", round(time.time() - t0, 3), "ready", db._onboarding_schema_ready)
""")
check("returns instantly (lock-free fast path), no deadlock", rc == 0 and "ready True" in out and float(out.split("elapsed")[1].split()[0]) < 1.0, out)

print("\n== first deploy: old schema, first request is GET /dashboard ==")
rc, out = run("""
    with a.app_context(): db.init_db()
    strip_columns(); db._onboarding_schema_ready = False
    c = a.test_client(); c.get("/signup")
    with c.session_transaction() as s: t = s["csrf_token"]
    with db.get_pool().connection() as cn: cn.execute("DELETE FROM auth_throttle")
    # sign up BEFORE the migration ran? the hook runs on that very request, so strip again after:
    c.post("/signup", data={"email": "new@lock.test", "password": "Str0ng-Passw0rd!", "timezone": "UTC"}, headers={"X-CSRF-Token": t, "X-Requested-With": "XMLHttpRequest"})
    strip_columns(); db._onboarding_schema_ready = False
    with db.get_pool().connection() as cn:
        cn.execute("INSERT INTO users (username,email,password_hash) VALUES ('lockuser2','user2@lock.test','x')")
    # sign a real session in for the old-schema DB
    with c.session_transaction() as s: pass
    t0 = time.time(); r = c.get("/dashboard"); dt = time.time() - t0
    print("status", r.status_code, "seconds", round(dt, 2), "flag", db._onboarding_schema_ready)
    with db.get_pool().connection() as cn:
        rows = cn.execute("SELECT email, onboarding_completed o FROM users WHERE email LIKE '%@lock.test' ORDER BY email").fetchall()
    print("rows", [(r["email"], r["o"]) for r in rows])
""")
check("first request on an old schema completes (no hang)", rc == 0 and "status" in out, out[-300:])
check("migration ran before the request used the DB (flag set)", "flag True" in out, out[-200:])
check("pre-existing accounts were backfilled to onboarding_completed=TRUE", "('old@lock.test', True)" in out and "('user2@lock.test', True)" in out, out[-300:])

print("\n== contended migration: schema old AND the request already holds a lock ==")
rc, out = run("""
    with a.app_context(): db.init_db()
    strip_columns(); db._onboarding_schema_ready = False
    with a.app_context():
        conn = db.get_db(); conn.execute("SELECT 1 FROM users LIMIT 1")
        t0 = time.time(); db.ensure_onboarding_schema(); dt = time.time() - t0
        print("gave up after", round(dt, 1), "s; ready", db._onboarding_schema_ready)
        conn.rollback()
        db.ensure_onboarding_schema()
        print("retry after the lock is released -> ready", db._onboarding_schema_ready)
""", timeout=60)
check("fails fast (lock_timeout ~5s) instead of hanging", rc == 0 and "gave up after" in out and float(out.split("gave up after")[1].split()[0]) < 9, out)
check("...and succeeds on retry once the lock is gone", "retry after the lock is released -> ready True" in out, out)

run("with a.app_context(): db.init_db()")     # leave the DB fully migrated
print(f"\n{P} passed, {F} failed"); sys.exit(1 if F else 0)



"""Regression: a freshly started worker whose FIRST request is a logged-in page view must not
deadlock on the lazy auth/onboarding/calendar migrations (each used to ALTER TABLE on a second
connection while the request's own connection held a lock on `users`).

Each scenario runs in a fresh process with a hard timeout:
    timeout 60 python tests/mc1_migration_lock.py
"""
import os, subprocess, sys, textwrap
HERE = os.path.dirname(os.path.abspath(__file__))
ENV = dict(os.environ, DATABASE_URL=os.environ.get("DATABASE_URL", "postgresql://sp:sp@localhost/spdb"),
           SECRET_KEY="t", OPENAI_API_KEY="x", EMAIL_SEND_SYNC="1")
P = F = 0
def check(name, cond, extra=""):
    global P, F
    P += bool(cond); F += (not cond)
    print(("PASS " if cond else "FAIL ") + name + (f"   [{extra}]" if extra else ""))

PRELUDE = f"""
import sys, time
sys.path.insert(0, {os.path.join(HERE, '..', 'backend')!r})
import db, app as appmod
a = appmod.app
def user():
    with db.get_pool().connection() as c:
        c.execute("DELETE FROM users WHERE email = 'lock2@mc1.test'")
        return c.execute("INSERT INTO users (username,email,password_hash,timezone,onboarding_completed,email_verified) VALUES ('lock2','lock2@mc1.test','x','UTC',TRUE,FALSE) RETURNING id").fetchone()["id"]
def client(uid):
    cl = a.test_client()
    with cl.session_transaction() as s: s.update(user_id=uid, username="lock2", sv=0, csrf_token="T")
    return cl
"""
def run(body, timeout=25):
    try:
        r = subprocess.run([sys.executable, "-c", PRELUDE + textwrap.dedent(body)], env=ENV, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout
    except subprocess.TimeoutExpired:
        return 124, "TIMEOUT (hung)"

rc, _ = run("with a.app_context(): db.init_db()"); check("database initialised", rc == 0)
for path in ("/calendar", "/dashboard"):
    rc, out = run(f"""
        uid = user(); cl = client(uid)          # nothing has warmed any schema flag in this process
        t = time.time(); r = cl.get("{path}")
        print("status", r.status_code, "secs", round(time.time() - t, 2))
        print("verify banner rendered:", b'id="spvb"' in r.data)
    """)
    check(f"fresh process, first request = logged-in GET {path} (unverified email -> verify banner) completes", rc == 0 and "status 200" in out, out[-200:])
    check(f"   ...and the verify banner rendered (the code path that used to deadlock)", "verify banner rendered: True" in out, out[-120:])

rc, out = run("""
    with a.app_context(): db.init_db()
    with db.get_pool().connection() as c:
        for col in ("email_verified", "newsletter_subscribed", "google_sub", "password_set"): c.execute(f"ALTER TABLE users DROP COLUMN IF EXISTS {col}")
    db._auth_schema_ready = False
    with a.app_context():
        conn = db.get_db(); conn.execute("SELECT 1 FROM users LIMIT 1")      # the request now holds a lock
        t = time.time(); db.ensure_auth_schema()
        print("gave up after", round(time.time() - t, 1), "ready", db._auth_schema_ready)
        conn.rollback(); db.ensure_auth_schema()
        print("retry ready", db._auth_schema_ready)
""", timeout=40)
check("contended auth migration fails fast (lock_timeout) instead of hanging, then succeeds on retry",
      rc == 0 and "retry ready True" in out and float(out.split("gave up after")[1].split()[0]) < 9, out[-200:])
run("with a.app_context(): db.init_db()")
run("""
with db.get_pool().connection() as c: c.execute("DELETE FROM users WHERE email = 'lock2@mc1.test'")
""")
print(f"\n{P} passed, {F} failed"); sys.exit(1 if F else 0)



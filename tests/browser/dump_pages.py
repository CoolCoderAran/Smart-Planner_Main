"""Render real dashboards (new user / with sample week / after clearing) to tests/browser/.out/
for the jsdom suite. Needs PostgreSQL:  DATABASE_URL=... python tests/browser/dump_pages.py"""
import os, sys
HERE = os.path.dirname(os.path.abspath(__file__)); OUT = os.path.join(HERE, ".out"); os.makedirs(OUT, exist_ok=True)
os.environ.setdefault("DATABASE_URL", "postgresql://sp:sp@localhost/spdb")
os.environ.update(SECRET_KEY="t", OPENAI_API_KEY="x", EMAIL_SEND_SYNC="1")
sys.path.insert(0, os.path.join(HERE, "..", "..", "backend"))
import app as appmod, db
a = appmod.app
with db.get_pool().connection() as cn: cn.execute("DELETE FROM users WHERE email LIKE '%@dom.test'")
with db.get_pool().connection() as cn: cn.execute("DELETE FROM auth_throttle")
c = a.test_client(); c.get("/signup")
tok = lambda: c.get("/signup") and __import__("flask").session  # unused helper kept simple below
with c.session_transaction() as s: t = s["csrf_token"]
c.post("/signup", data={"email": "a@dom.test", "password": "Str0ng-Passw0rd!", "timezone": "America/New_York"}, headers={"X-CSRF-Token": t, "X-Requested-With": "XMLHttpRequest"})
def token():
    with c.session_transaction() as s: return s["csrf_token"]
def dump(name): open(os.path.join(OUT, name), "w").write(c.get("/dashboard").get_data(as_text=True))
dump("dom_new.html")
c.post("/api/onboarding/complete", json={"study_mode": "finals_crunch"}, headers={"X-CSRF-Token": token()}); dump("dom_sample.html")
c.post("/api/onboarding/clear-sample", json={}, headers={"X-CSRF-Token": token()}); dump("dom_clear.html")
with db.get_pool().connection() as cn: cn.execute("DELETE FROM users WHERE email LIKE '%@dom.test'")
print("pages written to", OUT)



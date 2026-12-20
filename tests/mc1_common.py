"""Shared fixtures for the MegaCycle 1 suites. Each suite is small and meant to run in < 20 s:

    cd <repo> && DATABASE_URL=postgresql://sp:sp@localhost/spdb timeout 20 python tests/mc1_google.py
Use a THROWAWAY database."""
import os, sys, json
os.environ.setdefault("DATABASE_URL", "postgresql://sp:sp@localhost/spdb")
os.environ.update(SECRET_KEY="mc1-test-secret", OPENAI_API_KEY="x", CALENDAR_SYNC_INLINE="1", EMAIL_SEND_SYNC="1",
                  GOOGLE_CLIENT_ID="gid", GOOGLE_CLIENT_SECRET="gsecret", APP_BASE_URL="https://sp.example.com")
for k in ("RESEND_API_KEY",): os.environ.pop(k, None)
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, os.path.join(ROOT, "backend"))
import app as appmod, db, calendar_engine as eng, secret_box
from calendar_providers import base
app = appmod.app
with app.app_context():
    db.init_db(); db.ensure_onboarding_schema(); db.ensure_calendar_schema()

P = F = 0
def check(name, cond, extra=""):
    global P, F
    P += bool(cond); F += (not cond)
    print(("PASS " if cond else "FAIL ") + name + (f"   [{extra}]" if extra and not cond else ""))
def summary():
    print(f"\n{P} passed, {F} failed"); sys.exit(1 if F else 0)

def q(sql, *a):
    with db.get_pool().connection() as c:
        cur = c.execute(sql, a or None); return cur.fetchall() if cur.description else []
def one(sql, *a):
    r = q(sql, *a); return r[0] if r else None

def new_user(tag, tz="America/New_York"):
    q("DELETE FROM users WHERE email = %s", f"{tag}@mc1.test")
    return one("INSERT INTO users (username, email, password_hash, timezone, onboarding_completed) "
               "VALUES (%s, %s, 'x', %s, TRUE) RETURNING id", f"mc1_{tag}", f"{tag}@mc1.test", tz)["id"]

def add_event(uid, title, start, end, *, source="calendar", is_sample=False, all_day=0, desc="", loc=""):
    return one("""INSERT INTO events (user_id, title, description, location, start_time, end_time, is_all_day,
                                      source, is_sample, local_modified_at)
                  VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s, now() at time zone 'utc') RETURNING id""",
               uid, title, desc, loc, start, end, all_day, source, is_sample)["id"]

def ev(event_id):
    return one("SELECT * FROM events WHERE id=%s", event_id)

def cleanup():
    q("DELETE FROM users WHERE email LIKE '%@mc1.test'")

class FakeResp:
    def __init__(self, status=200, body=None, headers=None, content=None, text=None):
        self.status_code, self._body = status, body
        self.headers = headers or {}
        self.content = content if content is not None else (json.dumps(body).encode() if body is not None else b"")
        self.text = text if text is not None else self.content.decode("utf-8", "replace")
    def json(self):
        if self._body is None: raise ValueError("no json")
        return self._body
    def iter_content(self, chunk_size=65536):
        for i in range(0, len(self.content), chunk_size): yield self.content[i:i + chunk_size]



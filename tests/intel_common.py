"""Shared fixtures for the Syllabix Intelligence v2 suites (tests/intel_*.py), in the same style
as mc1_common.py. Each suite is small and meant to run in < 20 s:

    cd <repo> && DATABASE_URL=postgresql://sp:sp@localhost/spdb timeout 20 python tests/intel_scheduler.py
Use a THROWAWAY database. tests/run_intelligence.sh runs them all."""
import os, sys, json, uuid
from contextlib import contextmanager
from types import SimpleNamespace
os.environ.setdefault("DATABASE_URL", "postgresql://sp:sp@localhost/spdb")
os.environ.update(SECRET_KEY="intel-test-secret", CALENDAR_SYNC_INLINE="1", EMAIL_SEND_SYNC="1")
for k in ("OPENAI_API_KEY", "RESEND_API_KEY", "OPENAI_MODEL"): os.environ.pop(k, None)
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, os.path.join(ROOT, "backend"))
import app as appmod, db
app = appmod.app
app.config.update(TESTING=True)
with app.app_context():
    db.init_db(); db.ensure_onboarding_schema(); db.ensure_calendar_schema(); db.ensure_intelligence_schema()

P = F = 0
def check(name, cond, extra=""):
    global P, F
    P += bool(cond); F += (not cond)
    print(("PASS " if cond else "FAIL ") + name + (f"   [{extra}]" if extra and not cond else ""))
def summary():
    cleanup(); db.close_pool()
    print(f"\n{P} passed, {F} failed"); sys.exit(1 if F else 0)
def raises(exc_type, fn, *a, **kw):
    try:
        fn(*a, **kw)
    except exc_type:
        return True
    except Exception:  # noqa: BLE001 - wrong exception type counts as a failure
        return False
    return False

def q(sql, *a):
    with db.get_pool().connection() as c:
        cur = c.execute(sql, a or None); return [dict(r) for r in cur.fetchall()] if cur.description else []
def one(sql, *a):
    r = q(sql, *a); return r[0] if r else None

EMAIL_DOMAIN = "intel.test"
def new_user(tz="UTC"):
    name = f"intel_{uuid.uuid4().hex[:10]}"
    return one("INSERT INTO users (username, email, password_hash, timezone, onboarding_completed) "
               "VALUES (%s, %s, 'x', %s, TRUE) RETURNING id", name, f"{name}@{EMAIL_DOMAIN}", tz)["id"]

def add_task(uid, title, *, due=None, minutes=60, priority=2, difficulty=2, completed=0, parent=None):
    return one("""INSERT INTO planner_tasks (user_id, title, due_date, estimated_minutes, priority, difficulty,
                                             completed, parent_id)
                  VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id""",
               uid, title, due, minutes, priority, difficulty, completed, parent)["id"]

def add_event(uid, title, start, end, *, source="calendar", task=None, all_day=0, transparency="opaque",
              connection=None):
    return one("""INSERT INTO events (user_id, title, start_time, end_time, is_all_day, source, planner_task_id,
                                      transparency, connection_id)
                  VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id""",
               uid, title, start, end, all_day, source, task, transparency, connection)["id"]

def ev(event_id):
    return one("SELECT * FROM events WHERE id = %s", event_id)

def cleanup():
    q(f"DELETE FROM users WHERE email LIKE '%@{EMAIL_DOMAIN}'")

CSRF = "intel-csrf"
class Client:
    """Flask test client logged in as one user, sending the CSRF headers automatically."""
    def __init__(self, user_id):
        self.raw = app.test_client(); self.user_id = user_id
        with self.raw.session_transaction() as s:
            s.update(user_id=user_id, username=f"user{user_id}", sv=0, csrf_token=CSRF)
    def get(self, url, **kw):
        return self.raw.get(url, headers={"X-Requested-With": "XMLHttpRequest"}, **kw)
    def post(self, url, json=None, **kw):
        headers = {"X-CSRF-Token": CSRF, "X-Requested-With": "XMLHttpRequest"}
        headers.update(kw.pop("headers", {}))
        return self.raw.post(url, json=json, headers=headers, **kw)

def client(tz="UTC"):
    return Client(new_user(tz))


# ---------------------------------------------------------------------------
# Minimal stand-ins for the OpenAI SDK objects the code touches (openai 3.x shapes).
# ---------------------------------------------------------------------------
def completion(parsed=None, refusal=None, usage=(120, 80), model="gpt-test"):
    message = SimpleNamespace(parsed=parsed, refusal=refusal, content=None)
    return SimpleNamespace(
        choices=[SimpleNamespace(message=message, finish_reason="stop")],
        usage=SimpleNamespace(prompt_tokens=usage[0], completion_tokens=usage[1], total_tokens=sum(usage)),
        model=model)

class FakeStream:
    def __init__(self, events, final): self._events, self._final = events, final
    def __iter__(self):
        for event in self._events:
            if isinstance(event, Exception): raise event
            yield event
    def get_final_completion(self): return self._final

class FakeCompletions:
    def __init__(self, parse_result=None, parse_error=None, stream_events=None, stream_final=None, on_call=None):
        self.parse_result, self.parse_error = parse_result, parse_error
        self.stream_events, self.stream_final = stream_events or [], stream_final
        self.on_call = on_call          # called at the moment of the "network" call
        self.calls = []
    def parse(self, **kwargs):
        self.calls.append(kwargs)
        if self.on_call: self.on_call()
        if self.parse_error: raise self.parse_error
        return self.parse_result
    @contextmanager
    def stream(self, **kwargs):
        self.calls.append(kwargs)
        if self.on_call: self.on_call()
        yield FakeStream(self.stream_events, self.stream_final)

class FakeClient:
    def __init__(self, **kwargs):
        self.chat = SimpleNamespace(completions=FakeCompletions(**kwargs))
    @property
    def calls(self): return self.chat.completions.calls

def delta(text, parsed):
    return SimpleNamespace(type="content.delta", delta=text, snapshot="", parsed=parsed)
def refusal_delta(text):
    return SimpleNamespace(type="refusal.delta", delta=text, snapshot=text)

@contextmanager
def ai_configured(fake=None):
    """Pretend OPENAI_API_KEY is set and route every client construction to ``fake``."""
    import ai, openai_client
    old_key = os.environ.get("OPENAI_API_KEY")
    old_ai, old_get = ai.OpenAI, openai_client.get_client
    os.environ["OPENAI_API_KEY"] = "sk-test-key"
    if fake is not None:
        ai.OpenAI = lambda **_kw: fake
        openai_client.get_client = lambda: fake
    try:
        yield fake
    finally:
        ai.OpenAI, openai_client.get_client = old_ai, old_get
        if old_key is None: os.environ.pop("OPENAI_API_KEY", None)
        else: os.environ["OPENAI_API_KEY"] = old_key

def pool_in_use():
    """Connections currently checked out of the app pool."""
    stats = db.get_pool().get_stats()
    return stats.get("pool_size", 0) - stats.get("pool_available", 0)

def jdump(x):
    return json.dumps(x, default=str)[:300]

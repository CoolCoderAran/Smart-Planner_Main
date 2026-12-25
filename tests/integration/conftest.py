"""Integration layer: every test runs against the real Flask app on the session's fresh,
fully-migrated PostgreSQL database (see tests/conftest.py)."""
import itertools
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import psycopg
import pytest

import auth
import scheduling_data
import throttle
from support.dbtools import pool_in_use, wait_for_idle_pool
from support.sidecar import binary


@pytest.fixture(autouse=True)
def _real_database(app):
    """Fail the test that leaks a pooled connection (a request path that forgets to give one
    back would exhaust the pool in production)."""
    before = pool_in_use()
    yield
    leaked = wait_for_idle_pool()
    assert leaked <= before, f"{leaked} PostgreSQL connection(s) left checked out of the pool"


@pytest.fixture(autouse=True)
def _no_hidden_500s(request, caplog):
    """The app turns any unexpected exception into a generic 500 (so users never see a trace).
    That would also hide crashes from tests, so every integration test fails if the app logged
    one, unless it is marked ``allows_500`` (tests that inject a failure on purpose)."""
    yield
    if request.node.get_closest_marker("allows_500"):
        return
    crashes = [r for r in caplog.get_records("call") if r.name == "app" and r.getMessage() == "Unexpected error"]
    assert not crashes, "the app answered 500 UNEXPECTED_ERROR:\n" + "\n\n".join(
        (r.exc_text or "") for r in crashes)


@pytest.fixture(scope="session")
def engine_binary(tmp_path_factory):
    """The Go sidecar, built once (or named by GO_ENGINE_BIN)."""
    return binary(str(tmp_path_factory.mktemp("engine") / "engine"))


@pytest.fixture(scope="session")
def start_demo(app, sql, login):
    """``start_demo(place="203.0.113.7", **fields)``: somebody presses "Try Live Demo" on the login page, at an address of their
    own if none is given -> a Client signed in as that guest. Its ``raw`` is the browser that pressed the button."""
    places = (f"198.18.{n // 250}.{n % 250 + 1}" for n in itertools.count())

    def start(place=None, **fields):
        sql("DELETE FROM auth_throttle WHERE bucket LIKE 'demos/%'")                 # the tests are many visitors in a short time
        browser = app.test_client()
        browser.environ_base["HTTP_X_FORWARDED_FOR"] = place or next(places)
        browser.get("/login")
        with browser.session_transaction() as session:
            token = session["csrf_token"]
        answer = browser.post("/demo", data={"csrf_token": token, "timezone": "America/New_York", **fields})
        assert (answer.status_code, answer.headers["Location"]) == (302, "/planner"), answer.get_data(as_text=True)[:500]
        with browser.session_transaction() as session:
            guest = login(session["user_id"])
            guest.raw, guest.csrf = browser, session["csrf_token"]
        return guest
    return start


@pytest.fixture
def quota_used(app, sql):
    """``quota_used(user_id, "week plans", 6, "2 hours")``: the student asked for six of them two hours ago."""
    def use(user_id, what, n, age="0 seconds"):
        with app.app_context():
            key = throttle._digest(user_id)
        sql("""INSERT INTO auth_throttle (bucket, key, created_at)
               SELECT bucket, %s, (now() AT TIME ZONE 'UTC') - %s::interval
                 FROM unnest(%s::text[]) AS bucket, generate_series(1, %s)""", key, age, [f"{what}/minute", f"{what}/day"], n)
    return use


@pytest.fixture
def at_once():
    """``at_once(f, g, ...)`` runs the calls in parallel threads and returns their results in order."""
    def run(*calls):
        with ThreadPoolExecutor(len(calls)) as pool:
            return [future.result(60) for future in [pool.submit(call) for call in calls]]
    return run


@pytest.fixture(autouse=True)
def same_dice(monkeypatch):
    """The scheduler's random numbers depend on the date and on the number of the account, which is another one whenever
    a test is added somewhere. Neither may decide about a test: about one account in a hundred gets a plan in which
    "Sprint" misses a deadline more than "Minimal Churn". Returns the real ``load_inputs``."""
    real = scheduling_data.load_inputs

    def load_inputs(*args, **kw):
        tasks, events, existing, cfg, meta = real(*args, **kw)
        return tasks, events, existing, replace(cfg, seed=7), meta
    monkeypatch.setattr(scheduling_data, "load_inputs", load_inputs)
    return real


@pytest.fixture
def meet(monkeypatch):
    """``meet(module, "name")`` makes a race certain instead of likely: two threads that call the
    function leave it together, so both have finished that step before either goes on. ``when`` picks
    the call if the function is used for other things too.

    Where the fix for the race is a lock, the second thread can't get there. ``patience`` then says
    how long the first one waits before it goes on alone (its only effect on correct code)."""
    def install(module, name, patience=None, when=lambda *args: True):
        real, barrier, seen = getattr(module, name), threading.Barrier(2), threading.local()

        def together(*args, **kw):
            result = real(*args, **kw)
            if when(*args) and not getattr(seen, "done", False):
                seen.done = True
                try:
                    barrier.wait(patience or 20)
                except threading.BrokenBarrierError:
                    if patience is None:
                        raise
            return result
        monkeypatch.setattr(module, name, together)
    return install


@pytest.fixture
def times_out(monkeypatch):
    """``times_out("FROM focus_sessions")``: the database is too slow for every query with this text (``after=1``:
    from the second one on). PostgreSQL really cancels it, so the transaction is aborted and nothing works any
    more until somebody rolls back."""
    def install(text, after=0):
        real, seen = psycopg.Cursor.execute, itertools.count()

        def execute(self, query, *args, **kw):
            if text in str(query) and next(seen) >= after:
                real(self, "SET LOCAL statement_timeout = 1")
                real(self, "SELECT count(*) FROM generate_series(1, 1000000000)")
            return real(self, query, *args, **kw)
        monkeypatch.setattr(psycopg.Cursor, "execute", execute)
    return install


@pytest.fixture
def refuses_writes(sql):
    """``refuses_writes("events")``: from now on PostgreSQL fails every write to this table, as on a full disk.
    Returns a function that ends that."""
    def accept():
        sql("DROP FUNCTION IF EXISTS test_full_disk() CASCADE")

    def install(table):
        sql("""CREATE FUNCTION test_full_disk() RETURNS trigger LANGUAGE plpgsql AS
               $$ BEGIN RAISE EXCEPTION USING ERRCODE = 'disk_full', MESSAGE = 'could not extend file'; END $$""")
        sql(f"""CREATE TRIGGER test_full_disk BEFORE INSERT OR UPDATE OR DELETE ON {table}
                FOR EACH ROW EXECUTE FUNCTION test_full_disk()""")
        return accept
    yield install
    accept()


@pytest.fixture
def account_deleted_meanwhile(monkeypatch, sql):
    """From now on every account vanishes (deleted in another tab) right after a request has checked its session."""
    real = auth.get_authenticated_user_id

    def checked():
        user_id = real()
        sql("DELETE FROM users WHERE id = %s", user_id)
        return user_id
    monkeypatch.setattr(auth, "get_authenticated_user_id", checked)


@pytest.fixture
def statements(monkeypatch):
    """Every SQL statement sent since the test asked for this (clear the list to start again)."""
    sent = []
    for name in ("execute", "executemany"):
        def record(self, query, *args, real=getattr(psycopg.Cursor, name), **kw):
            sent.append(str(query))
            return real(self, query, *args, **kw)
        monkeypatch.setattr(psycopg.Cursor, name, record)
    return sent

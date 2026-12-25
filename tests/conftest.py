"""Shared fixtures for the whole Syllabix suite.

Layers (see tests/README.md):
  tests/unit/         pure logic, no database          -> marker ``unit``
  tests/property/     Hypothesis property/fuzz tests   -> marker ``property``
  tests/integration/  real Flask + PostgreSQL           -> marker ``integration``
  tests/e2e/          headless Chromium + jsdom (Node)  -> marker ``e2e``

PostgreSQL: the session creates a brand-new database (``syllabix_test_<pid>``) on the server
named by ``TEST_DATABASE_URL`` (or ``DATABASE_URL``), applies every migration from scratch, and
drops it at the end. Nothing touches the database you develop against. If the role can't
create databases, the suite falls back to the configured database itself (it must be a
THROWAWAY one, as before).
"""
import os
import sys
import uuid
from types import SimpleNamespace

import pytest

TESTS = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(TESTS)
BACKEND = os.path.join(ROOT, "backend")
for _path in (BACKEND, TESTS):
    if _path not in sys.path:
        sys.path.insert(0, _path)

# Deterministic, offline defaults. Backend modules read these at import or call time; tests
# that need a provider "configured" set it with monkeypatch for their own duration.
os.environ.update(SECRET_KEY="syllabix-test-secret", CALENDAR_SYNC_INLINE="1", EMAIL_SEND_SYNC="1")
for _key in ("ASSEMBLYAI_API_KEY", "OPENAI_API_KEY", "OPENAI_MODEL", "OPENAI_BASE_URL", "USE_GO_AI_STREAM", "RESEND_API_KEY", "RESEND_FROM_EMAIL", "RESEND_FROM",
             "RESEND_AUDIENCE_ID", "EMAIL_FROM", "SMTP_HOST", "SMTP_PORT", "SMTP_USER", "SMTP_PASS", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "MS_CLIENT_ID", "MS_CLIENT_SECRET",
             "APP_BASE_URL", "FLASK_ENV", "RENDER", "RENDER_EXTERNAL_URL", "CALENDAR_ENCRYPTION_KEY", "ICS_ALLOW_PRIVATE_HOSTS",
             "APPLE_CALDAV_BASE_URL", "APPLE_CALDAV_ALLOW_HOSTS", "DEMO_MODE"):
    os.environ.pop(_key, None)

BASE_DB_URL = (os.environ.get("TEST_DATABASE_URL") or os.environ.get("DATABASE_URL")
               or "postgresql://sp:sp@localhost/spdb")
TEST_DB_NAME = f"syllabix_test_{os.getpid()}"
LAYERS = ("unit", "property", "integration", "e2e")

try:  # Hypothesis is a test-only dependency (requirements-dev.txt)
    from hypothesis import HealthCheck, settings

    # "default" and "ci" try the same examples on every run, so a red run is always reproducible.
    # HYPOTHESIS_PROFILE=explore looks for new failures with fresh random examples.
    settings.register_profile("default", max_examples=60, deadline=None, derandomize=True, print_blob=True,
                              suppress_health_check=[HealthCheck.too_slow])
    settings.register_profile("explore", max_examples=500, deadline=None, print_blob=True,
                              suppress_health_check=[HealthCheck.too_slow])
    settings.register_profile("ci", max_examples=200, deadline=None, derandomize=True, print_blob=True,
                              suppress_health_check=[HealthCheck.too_slow])
    settings.register_profile("quick", max_examples=15, deadline=None,
                              suppress_health_check=[HealthCheck.too_slow])
    settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "default"))
except ImportError:         # property tests are skipped with a clear reason instead
    pass


def pytest_sessionfinish(session):
    """On a CI server every test has to run: a browser that is missing must not look like a passed browser test."""
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    if os.environ.get("CI") and reporter and reporter.stats.get("skipped") and not session.exitstatus:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
        reporter.write_line("\nSkipped tests count as failures here, because CI is set.", red=True)


@pytest.hookimpl(optionalhook=True)
def pytest_xdist_make_scheduler(config, log):
    """``pytest -n 4`` is enough: the tests of a file always stay in one process. Some of them share a student."""
    from xdist.scheduler import LoadFileScheduling
    if config.option.dist == "load":            # nobody asked for anything else
        return LoadFileScheduling(config, log)


def pytest_collection_modifyitems(config, items):
    """Mark every test with its layer from its directory, so ``-m unit`` etc. just work."""
    for item in items:
        rel = os.path.relpath(str(item.path), TESTS).split(os.sep)
        if rel and rel[0] in LAYERS:
            item.add_marker(getattr(pytest.mark, rel[0]))


# ---------------------------------------------------------------------------
# Pure sample data (fast; usable from any layer)
# ---------------------------------------------------------------------------

@pytest.fixture(scope="session")
def scheduler_config():
    """``scheduler_config(now, tz=New York, **overrides)`` -> mcts_scheduler.SchedulerConfig."""
    from support.samples import scheduler_config as make
    return make


@pytest.fixture
def crunch_week():
    """``crunch_week(now)`` -> (tasks, events) for an over-full week with a DAG bottleneck."""
    from support.samples import crunch_week as make
    return make


@pytest.fixture
def focus_log():
    """``focus_log(now, days=10)`` -> telemetry SessionSamples with a clear energy pattern."""
    from support.samples import focus_log as make
    return make


# ---------------------------------------------------------------------------
# PostgreSQL + Flask (lazy: only integration and e2e tests pull these in)
# ---------------------------------------------------------------------------

def _dsn(url, dbname):
    from psycopg.conninfo import make_conninfo
    return make_conninfo(url, dbname=dbname)


@pytest.fixture(scope="session")
def database():
    """A brand-new database for this test session (dropped afterwards)."""
    import psycopg
    try:
        admin = psycopg.connect(_dsn(BASE_DB_URL, "postgres"), autocommit=True, connect_timeout=5)
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"PostgreSQL is not reachable at TEST_DATABASE_URL/DATABASE_URL ({exc.__class__.__name__}: {exc})")
    try:
        admin.execute(f'DROP DATABASE IF EXISTS "{TEST_DB_NAME}"')
        admin.execute(f'CREATE DATABASE "{TEST_DB_NAME}"')
        url, created = _dsn(BASE_DB_URL, TEST_DB_NAME), True
    except psycopg.Error:
        url, created = BASE_DB_URL, False         # no CREATEDB privilege: use the throwaway DB as-is
    os.environ["DATABASE_URL"] = url
    info = SimpleNamespace(url=url, name=TEST_DB_NAME if created else None, created=created,
                           admin=admin, base_url=BASE_DB_URL)
    yield info
    import db
    db.close_pool()
    if created:
        admin.execute(f'DROP DATABASE IF EXISTS "{TEST_DB_NAME}" WITH (FORCE)')
    admin.close()


@pytest.fixture(scope="session")
def scratch_database(database):
    """``scratch_database(tag)`` -> URL of another brand-new database (dropped at session end),
    for tests that must start from an empty schema or mutate it (migrations, lock tests)."""
    if not database.created:
        pytest.skip("needs CREATEDB to make a scratch database")
    made = []

    def make(tag):
        name = f"{TEST_DB_NAME}_{tag}"
        database.admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        database.admin.execute(f'CREATE DATABASE "{name}"')
        made.append(name)
        return _dsn(database.base_url, name)

    yield make
    for name in made:
        database.admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


@pytest.fixture(scope="session")
def app(database):
    """The real Flask app on the session database, fully migrated (every lazy migration and
    every versioned backend/migrations/*.sql)."""
    import app as appmod
    import db
    appmod.app.config.update(TESTING=True)
    with appmod.app.app_context():
        db.init_db()
        db.ensure_schema()
    assert db._sql_migrations_ready, "versioned SQL migrations failed to apply"
    return appmod.app


class SQL:
    """``sql("SELECT ...", *args)`` -> list of dict rows (autocommitted on a pooled connection);
    ``sql.one(...)`` -> first row or None; ``sql.scalar(...)`` -> first column of the first row."""

    def __call__(self, query, *args):
        import db
        with db.get_pool().connection() as conn:
            cur = conn.execute(query, args or None)
            return [dict(r) for r in cur.fetchall()] if cur.description else []

    def one(self, query, *args):
        rows = self(query, *args)
        return rows[0] if rows else None

    def scalar(self, query, *args):
        row = self.one(query, *args)
        return None if row is None else next(iter(row.values()))

    def insert(self, table, returning="id", **cols):
        keys = ", ".join(cols)
        marks = ", ".join(["%s"] * len(cols))
        row = self.one(f"INSERT INTO {table} ({keys}) VALUES ({marks}) RETURNING {returning}", *cols.values())
        return row[returning]


@pytest.fixture(scope="session")
def sql(app):
    return SQL()


CSRF = "test-csrf-token"


class Client:
    """A Flask test client signed in as one user. JSON helpers send the CSRF header and
    ``X-Requested-With`` (as the real front end does); ``raw`` is the bare test client."""

    def __init__(self, flask_app, user_id, csrf=CSRF):
        self.app, self.user_id, self.csrf = flask_app, user_id, csrf
        self.raw = flask_app.test_client()
        with self.raw.session_transaction() as s:
            s.update(user_id=user_id, username=f"user{user_id}", sv=0, csrf_token=csrf)

    def _headers(self, extra, csrf=True, xhr=True):
        headers = {}
        if xhr:
            headers["X-Requested-With"] = "XMLHttpRequest"
        if csrf:
            headers["X-CSRF-Token"] = self.csrf
        headers.update(extra or {})
        return headers

    def get(self, url, xhr=True, headers=None, **kw):
        return self.raw.get(url, headers=self._headers(headers, csrf=False, xhr=xhr), **kw)

    def post(self, url, json=None, xhr=True, csrf=True, headers=None, **kw):
        return self.raw.post(url, json=json, headers=self._headers(headers, csrf=csrf, xhr=xhr), **kw)

    def patch(self, url, json=None, headers=None, **kw):
        return self.raw.patch(url, json=json, headers=self._headers(headers), **kw)

    def delete(self, url, headers=None, **kw):
        return self.raw.delete(url, headers=self._headers(headers), **kw)

    def other_device(self):
        """The same account signed in from a second browser."""
        return Client(self.app, self.user_id, self.csrf)


@pytest.fixture(scope="session")
def make_user(sql):
    """``make_user(tz="UTC", **users_columns)`` -> a new account id (onboarding already done)."""
    def make(tz="UTC", **cols):
        name = f"u_{uuid.uuid4().hex[:12]}"
        row = {"username": name, "email": f"{name}@syllabix.test", "password_hash": "x", "timezone": tz,
               "onboarding_completed": True}
        row.update(cols)
        return sql.insert("users", **row)
    return make


@pytest.fixture(scope="session")
def login(app):
    """``login(user_id)`` -> a signed-in Client for that account."""
    return lambda user_id: Client(app, user_id)


@pytest.fixture(scope="session")
def make_client(app, make_user):
    """``make_client(tz="UTC", **users_columns)`` -> a signed-in Client for a brand-new account."""
    return lambda tz="UTC", **cols: Client(app, make_user(tz, **cols))


@pytest.fixture
def client(make_client):
    """A signed-in client for a brand-new (UTC) account."""
    return make_client()


@pytest.fixture
def anon(app):
    """A signed-out browser (plain Flask test client)."""
    return app.test_client()


@pytest.fixture(scope="session")
def seed(sql):
    """Direct-to-PostgreSQL row factories (for state the HTTP API can't create, e.g. history)."""
    def task(user_id, title="Task", **cols):
        return sql.insert("planner_tasks", user_id=user_id, title=title, **cols)

    def event(user_id, title, start, end, **cols):
        return sql.insert("events", user_id=user_id, title=title, start_time=start, end_time=end, **cols)

    def focus_session(user_id, **cols):
        cols.setdefault("status", "completed")
        return sql.insert("focus_sessions", user_id=user_id, **cols)

    return SimpleNamespace(task=task, event=event, focus_session=focus_session)


@pytest.fixture
def use_ai(monkeypatch):
    """Turn Syllabix AI on for this test, routed to a fake OpenAI client.

    ``use_ai(*replies, stream_events=..., stream_final=..., on_call=..., parse_fn=...)`` or
    ``use_ai(fake=FakeOpenAI(...))`` -> the fake (inspect ``fake.calls``)."""
    import openai_client
    from support.fakes import FakeOpenAI

    def install(*replies, fake=None, **kw):
        fake = fake or FakeOpenAI(*replies, **kw)
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test-key")
        monkeypatch.setattr(openai_client, "get_client", lambda: fake)
        return fake

    return install


@pytest.fixture
def assemblyai(monkeypatch):
    """Voice input switched on, and a stand-in for AssemblyAI behind it: set ``.answers``, look at ``.heard``. The chat itself has a
    key as well, or its page would have no microphone."""
    import voice
    from support.fakes import FakeAssemblyAI
    fake = FakeAssemblyAI()
    monkeypatch.setenv("ASSEMBLYAI_API_KEY", fake.key)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-key")
    monkeypatch.setattr(voice, "ADDRESS", fake.address)
    yield fake
    fake.close()


@pytest.fixture
def resend_fake(monkeypatch):
    """Resend stubbed in-process (records emails/contacts; can fail or hold a send open)."""
    from support.fakes import FakeResend
    return FakeResend().install(monkeypatch)

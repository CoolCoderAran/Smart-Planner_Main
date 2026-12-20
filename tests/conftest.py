"""Shared pytest fixtures for the Syllabix Intelligence v2 suites (tests/test_*.py).

PostgreSQL only, like the app. Point DATABASE_URL (or TEST_DATABASE_URL) at a THROWAWAY database:

    DATABASE_URL=postgresql://user:pw@localhost/spdb python -m pytest tests -q

The older script-style suites (tests/mc1_*.py, tests/part*.py) are unaffected; pytest does not
collect them.
"""
import os
import sys
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

if os.environ.get("TEST_DATABASE_URL"):
    os.environ["DATABASE_URL"] = os.environ["TEST_DATABASE_URL"]
if not os.environ.get("DATABASE_URL"):
    raise RuntimeError("Set DATABASE_URL (or TEST_DATABASE_URL) to a throwaway PostgreSQL database.")
os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.update(FLASK_ENV="testing", CALENDAR_SYNC_INLINE="1", EMAIL_SEND_SYNC="1")
for _key in ("OPENAI_API_KEY", "RESEND_API_KEY"):
    os.environ.pop(_key, None)

import app as app_module  # noqa: E402  (env must be configured first)
import db  # noqa: E402

CSRF = "test-csrf-token"
EMAIL_DOMAIN = "intel-v2.test"


@pytest.fixture(scope="session")
def flask_app():
    app_module.app.config.update(TESTING=True)
    with app_module.app.app_context():
        db.init_db()
    yield app_module.app
    with db.get_pool().connection() as conn:
        conn.execute("DELETE FROM users WHERE email LIKE %s", (f"%@{EMAIL_DOMAIN}",))
    db.close_pool()


@pytest.fixture
def make_user(flask_app):
    def _make(timezone_name="UTC"):
        username = f"u_{uuid.uuid4().hex[:10]}"
        with db.get_pool().connection() as conn:
            return conn.execute(
                """INSERT INTO users (username, email, password_hash, timezone, onboarding_completed)
                   VALUES (%s, %s, 'x', %s, TRUE) RETURNING id""",
                (username, f"{username}@{EMAIL_DOMAIN}", timezone_name),
            ).fetchone()["id"]
    return _make


class Client:
    """Test client logged in as one user, sending CSRF headers automatically."""

    def __init__(self, flask_app, user_id):
        self.raw = flask_app.test_client()
        self.user_id = user_id
        with self.raw.session_transaction() as sess:
            sess.update(user_id=user_id, username=f"user{user_id}", sv=0, csrf_token=CSRF)

    def get(self, url, **kw):
        return self.raw.get(url, headers={"X-Requested-With": "XMLHttpRequest"}, **kw)

    def post(self, url, json=None, **kw):
        headers = {"X-CSRF-Token": CSRF, "X-Requested-With": "XMLHttpRequest"}
        headers.update(kw.pop("headers", {}))
        return self.raw.post(url, json=json, headers=headers, **kw)


@pytest.fixture
def client(flask_app, make_user):
    return Client(flask_app, make_user())


@pytest.fixture
def client_factory(flask_app, make_user):
    def _factory(timezone_name="UTC"):
        return Client(flask_app, make_user(timezone_name))
    return _factory


def query(flask_app, sql, params=()):
    with db.get_pool().connection() as conn:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


def execute(flask_app, sql, params=()):
    """Run one statement and commit. Returns the RETURNING id when the SQL has one."""
    with db.get_pool().connection() as conn:
        cur = conn.execute(sql, params)
        row = cur.fetchone() if cur.description else None
        return row["id"] if row and "id" in row else None

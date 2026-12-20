"""The Intelligence v2 migration (backend/migrations/intelligence_v2.sql) follows the same
lock-safe pattern as the auth/onboarding/calendar migrations: a catalog-only fast path, and a
lock_timeout so a contended ALTER gives up fast instead of deadlocking the request.

Uses a THROWAWAY database: it drops and re-adds the additive v2 column ``events.transparency``.
"""
import time

import db


def _transparency_present():
    with db.get_pool().connection() as conn:
        return conn.execute(
            """SELECT 1 FROM information_schema.columns
                WHERE table_schema = current_schema() AND table_name = 'events'
                  AND column_name = 'transparency'"""
        ).fetchone() is not None


def test_steady_state_is_lock_free(flask_app):
    db._intelligence_schema_ready = False
    with flask_app.app_context():
        conn = db.get_db()
        conn.execute("SELECT 1 FROM events LIMIT 1")          # request holds ACCESS SHARE on events
        started = time.monotonic()
        db.ensure_intelligence_schema()
        assert db._intelligence_schema_ready and time.monotonic() - started < 1.0
        conn.rollback()


def test_contended_migration_fails_fast_then_applies_and_keeps_rows(flask_app, make_user):
    uid = make_user()
    with db.get_pool().connection() as conn:
        event_id = conn.execute(
            """INSERT INTO events (user_id, title, start_time, end_time)
               VALUES (%s, 'keep me', '2030-01-01 10:00:00', '2030-01-01 11:00:00') RETURNING id""",
            (uid,),
        ).fetchone()["id"]
        conn.execute("ALTER TABLE events DROP COLUMN IF EXISTS transparency")
    db._intelligence_schema_ready = False

    with flask_app.app_context():
        conn = db.get_db()
        conn.execute("SELECT 1 FROM events LIMIT 1")          # the request already holds a lock
        started = time.monotonic()
        db.ensure_intelligence_schema()
        assert not db._intelligence_schema_ready              # gave up instead of hanging
        assert time.monotonic() - started < 9
        conn.rollback()

    db.ensure_intelligence_schema()                            # next request: applies cleanly
    assert db._intelligence_schema_ready and _transparency_present()
    with db.get_pool().connection() as conn:
        row = conn.execute("SELECT title, transparency FROM events WHERE id = %s", (event_id,)).fetchone()
    assert row == {"title": "keep me", "transparency": "opaque"}

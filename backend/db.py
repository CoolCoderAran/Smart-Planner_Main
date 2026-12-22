from __future__ import annotations

import atexit
import logging
import os
import threading

import psycopg
from flask import g
from psycopg.pq import TransactionStatus
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool


_pool: ConnectionPool | None = None
_pool_lock = threading.RLock()


def _database_url() -> str:
    """Return the configured PostgreSQL URL."""
    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        raise RuntimeError(
            "DATABASE_URL is required. Configure a PostgreSQL connection URL; "
            "SQLite is not supported."
        )
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    return url


def _check_connection(connection) -> None:
    """Never hand out a connection that the server has closed. After a restart of the database all idle ones are dead;
    they are replaced together here, because the pool waits 1, 2, 4, 8... seconds between one it finds and the next."""
    try:
        ConnectionPool.check_connection(connection)
    except psycopg.Error:
        _pool.check()
        raise


def init_pool(*, min_size: int = 1, max_size: int = 10) -> ConnectionPool:
    """Create the process-wide Psycopg pool exactly once per process."""
    global _pool
    if min_size < 1 or max_size < min_size:
        raise ValueError("Pool sizes must satisfy 1 <= min_size <= max_size.")

    with _pool_lock:
        if _pool is None:
            pool = ConnectionPool(
                conninfo=_database_url(),
                min_size=min_size,
                max_size=max_size,
                kwargs={"row_factory": dict_row},
                check=_check_connection,
                open=False,
                name="syllabix-postgres",
            )
            try:
                pool.open(wait=True)
            except Exception:
                pool.close()
                raise
            _pool = pool
        return _pool


def get_pool() -> ConnectionPool:
    """Return the initialized process-wide connection pool."""
    with _pool_lock:
        pool = _pool
    return pool if pool is not None else init_pool()


def get_db():
    """Return the request-scoped pooled PostgreSQL connection."""
    if "db" not in g:
        g.db = get_pool().getconn()
    return g.db


def lock(connection, what, key) -> None:
    """Until the end of the transaction, make everyone else who locks the same thing wait."""
    connection.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"{what}:{key}",))


def lock_user_schedule(connection, user_id) -> None:
    """Serialize writers of one student's AI-managed schedule (rebalance apply, syllabus import,
    undo/restore) for the rest of the transaction. Two tabs applying two plans at once would
    otherwise both read the same blocks and both create replacements."""
    lock(connection, "syllabix-schedule", user_id)


def each(connection, sql, rows) -> list:
    """Run one statement (with a RETURNING clause) for many rows of parameters in a single round trip.
    Returns what each of them gave back: its first row, or None."""
    results = []
    if rows:
        with connection.cursor() as cursor:
            cursor.executemany(sql, rows, returning=True)
            results.append(cursor.fetchone())
            while cursor.nextset():
                results.append(cursor.fetchone())
    return results


def release_db() -> None:
    """Hand the request connection back to the pool before a long wait (an OpenAI call), so a
    slow upstream can't pin pool connections. Commit first: unfinished work is rolled back,
    exactly as at teardown. The next get_db() in this request checks out a connection again."""
    close_db()


def close_db(exception=None) -> None:
    """Roll back unfinished request work and return the connection to the pool."""
    connection = g.pop("db", None)
    if connection is None:
        return

    with _pool_lock:
        pool = _pool
    try:
        if connection.info.transaction_status != TransactionStatus.IDLE:
            connection.rollback()
    except psycopg.Error:       # the database went away: the pool replaces the connection
        logging.getLogger("syllabix.db").warning("Lost a database connection", exc_info=True)
    finally:
        if pool is not None:
            pool.putconn(connection)
        else:
            connection.close()


# Auth-related schema, applied by `flask init-db` AND lazily by
# ensure_auth_schema() so a deploy that forgets to re-run init-db cannot break
# sign-up. Every statement is idempotent.
AUTH_SCHEMA_STATEMENTS = (
    "ALTER TABLE users "
    "ADD COLUMN IF NOT EXISTS email_verified BOOLEAN NOT NULL DEFAULT FALSE",
    "ALTER TABLE users "
    "ADD COLUMN IF NOT EXISTS newsletter_subscribed BOOLEAN NOT NULL DEFAULT FALSE",
    # Google Sign-In: ``google_sub`` is Google's stable account id (never the email,
    # which can change). ``password_set`` is FALSE for accounts created through
    # Google, whose ``password_hash`` is an unguessable placeholder nobody knows.
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS google_sub TEXT",
    "ALTER TABLE users "
    "ADD COLUMN IF NOT EXISTS password_set BOOLEAN NOT NULL DEFAULT TRUE",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_google_sub "
    "ON users (google_sub) WHERE google_sub IS NOT NULL",
    """
    CREATE TABLE IF NOT EXISTS auth_throttle (
        id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
        bucket TEXT NOT NULL,
        key TEXT NOT NULL,
        created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_auth_throttle_lookup "
    "ON auth_throttle (bucket, key, created_at)",
)

_auth_schema_ready = False


_AUTH_USER_COLUMNS = {"email_verified", "newsletter_subscribed", "google_sub", "password_set"}


def _auth_schema_complete(connection) -> bool:
    """Catalog-only check (no table locks): the auth columns and throttle table all exist."""
    columns = {
        row["column_name"] for row in connection.execute(
            """SELECT column_name FROM information_schema.columns
                WHERE table_schema = current_schema() AND table_name = 'users'"""
        ).fetchall()
    }
    throttle = connection.execute(
        """SELECT 1 FROM information_schema.tables
            WHERE table_schema = current_schema() AND table_name = 'auth_throttle'"""
    ).fetchone()
    return _AUTH_USER_COLUMNS <= columns and throttle is not None


def ensure_auth_schema() -> None:
    """Apply AUTH_SCHEMA_STATEMENTS once per process (cheap, idempotent, race-safe).

    Uses its OWN connection, so if it ever has to ALTER it needs table locks that the calling
    request's connection may already hold; that would block the request against itself. Hence:
    a lock-free catalog fast path (the steady state never issues an ALTER), a lock_timeout so a
    contended migration fails fast instead of hanging, and a before_request hook that runs it
    before the request opens its own connection (see ensure_onboarding_schema).
    """
    global _auth_schema_ready
    if _auth_schema_ready:
        return
    try:
        with get_pool().connection() as connection:
            if _auth_schema_complete(connection):
                _auth_schema_ready = True
                return
            connection.execute("SET LOCAL lock_timeout = '5s'")
            connection.execute("SELECT pg_advisory_xact_lock(741852963)")
            for statement in AUTH_SCHEMA_STATEMENTS:
                connection.execute(statement)
        _auth_schema_ready = True
    except Exception:  # noqa: BLE001 - surface via normal query errors instead
        logging.getLogger("syllabix.db").warning(
            "Could not apply auth schema (will retry); run `flask init-db`.", exc_info=True
        )


# Cycle 4: onboarding + sample data. Applied by `flask init-db` AND lazily by
# ensure_onboarding_schema() (called by the dashboard, onboarding API, Terra context and
# anything that filters on is_sample), so a deploy that skips init-db cannot break pages.
# Every statement is idempotent.
STUDY_MODES = ("finals_crunch", "daily_flow", "balanced")

ONBOARDING_SCHEMA_STATEMENTS = (
    "ALTER TABLE users "
    "ADD COLUMN IF NOT EXISTS onboarding_completed BOOLEAN NOT NULL DEFAULT FALSE",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS study_mode TEXT",
    "ALTER TABLE users "
    "ADD COLUMN IF NOT EXISTS has_sample_data BOOLEAN NOT NULL DEFAULT FALSE",
    """
    DO $$
    BEGIN
        IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'users_study_mode_check') THEN
            ALTER TABLE users ADD CONSTRAINT users_study_mode_check
                CHECK (study_mode IS NULL OR study_mode IN
                       ('finals_crunch', 'daily_flow', 'balanced'));
        END IF;
    END $$
    """,
    # The marker that lets "clear sample data" delete ONLY seeded rows.
    "ALTER TABLE planner_tasks ADD COLUMN IF NOT EXISTS is_sample BOOLEAN NOT NULL DEFAULT FALSE",
    "ALTER TABLE events ADD COLUMN IF NOT EXISTS is_sample BOOLEAN NOT NULL DEFAULT FALSE",
    "ALTER TABLE focus_sessions ADD COLUMN IF NOT EXISTS is_sample BOOLEAN NOT NULL DEFAULT FALSE",
    # Partial indexes: tiny, because almost no rows are samples.
    "CREATE INDEX IF NOT EXISTS idx_planner_tasks_sample ON planner_tasks (user_id) WHERE is_sample",
    "CREATE INDEX IF NOT EXISTS idx_events_sample ON events (user_id) WHERE is_sample",
    "CREATE INDEX IF NOT EXISTS idx_focus_sessions_sample ON focus_sessions (user_id) WHERE is_sample",
)

_onboarding_schema_ready = False


def _apply_onboarding_schema(connection) -> None:
    """Run the onboarding migration on ``connection`` (caller holds the advisory lock).

    Accounts that existed before this migration must NOT be walked through onboarding or
    given a sample week on top of their real data, so the first time the column appears
    they are marked completed. Only accounts created afterwards start at FALSE.
    """
    already_migrated = connection.execute(
        """SELECT 1 FROM information_schema.columns
            WHERE table_schema = current_schema()
              AND table_name = 'users' AND column_name = 'onboarding_completed'"""
    ).fetchone()
    for statement in ONBOARDING_SCHEMA_STATEMENTS:
        connection.execute(statement)
    if not already_migrated:
        connection.execute("UPDATE users SET onboarding_completed = TRUE")


def _onboarding_schema_complete(connection) -> bool:
    """True when every Cycle 4 column and the CHECK constraint already exist.

    Reads only the catalogs, so it takes no table locks: in the steady state (always, after
    the first deploy) nothing needs ALTERing and nothing can block.
    """
    wanted = {("users", "onboarding_completed"), ("users", "study_mode"),
              ("users", "has_sample_data"), ("planner_tasks", "is_sample"),
              ("events", "is_sample"), ("focus_sessions", "is_sample")}
    present = {
        (row["table_name"], row["column_name"])
        for row in connection.execute(
            """SELECT table_name, column_name FROM information_schema.columns
                WHERE table_schema = current_schema()
                  AND column_name IN ('onboarding_completed', 'study_mode',
                                      'has_sample_data', 'is_sample')"""
        ).fetchall()
    }
    constraint = connection.execute(
        "SELECT 1 FROM pg_constraint WHERE conname = 'users_study_mode_check'"
    ).fetchone()
    return wanted <= present and constraint is not None


def ensure_onboarding_schema() -> None:
    """Apply the onboarding migration once per process (cheap, idempotent, race-safe).

    IMPORTANT: this uses its OWN pooled connection. If it has to ALTER, it needs table locks
    that the calling request's connection may already hold (a request that has run a query
    keeps its ACCESS SHARE lock until it ends), which would deadlock the request against
    itself. So it is also run from a before_request hook, before any request connection
    exists, and the ALTER path uses a lock_timeout: if it can't get its locks quickly it
    gives up and retries on the next request instead of hanging this one.
    """
    global _onboarding_schema_ready
    if _onboarding_schema_ready:
        return
    try:
        with get_pool().connection() as connection:
            if _onboarding_schema_complete(connection):
                _onboarding_schema_ready = True
                return
            connection.execute("SET LOCAL lock_timeout = '5s'")
            connection.execute("SELECT pg_advisory_xact_lock(741852963)")
            _apply_onboarding_schema(connection)
        _onboarding_schema_ready = True
    except Exception:  # noqa: BLE001 - surface via normal query errors instead
        logging.getLogger("syllabix.db").warning(
            "Could not apply onboarding schema (will retry); run `flask init-db`.", exc_info=True
        )


# ---------------------------------------------------------------------------
# MegaCycle 1: multi-provider calendar sync. Same lock-free, idempotent, lazily applied
# pattern as the onboarding migration above (catalog fast path -> lock_timeout -> advisory
# lock), run from the before_request hook before a request opens its own connection.
# ---------------------------------------------------------------------------
CALENDAR_SCHEMA_STATEMENTS = (
    # One row per connected calendar (Google, Microsoft, Apple, or an .ics source).
    # Every credential column is Fernet-encrypted (backend/secret_box.py); none is ever
    # returned by an API or written to a log.
    """
    CREATE TABLE IF NOT EXISTS calendar_connections (
        id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
        user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        provider TEXT NOT NULL CHECK (provider IN ('google', 'microsoft', 'apple', 'ics')),
        external_calendar_id TEXT NOT NULL DEFAULT 'primary',
        display_name TEXT NOT NULL DEFAULT '',
        account_label TEXT NOT NULL DEFAULT '',
        access_token_enc TEXT,
        refresh_token_enc TEXT,
        token_expiry TIMESTAMP WITHOUT TIME ZONE,
        granted_scope TEXT NOT NULL DEFAULT '',
        credentials_enc TEXT,
        source_url_enc TEXT,
        sync_token TEXT,
        is_visible BOOLEAN NOT NULL DEFAULT TRUE,
        is_default_target BOOLEAN NOT NULL DEFAULT FALSE,
        can_write BOOLEAN NOT NULL DEFAULT FALSE,
        status TEXT NOT NULL DEFAULT 'connected'
            CHECK (status IN ('connected', 'error', 'needs_reauth')),
        last_synced_at TIMESTAMP WITHOUT TIME ZONE,
        last_error TEXT,
        last_error_at TIMESTAMP WITHOUT TIME ZONE,
        created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE (user_id, provider, external_calendar_id)
    )
    """,
    # At most one "new events go here" target per student.
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_calendar_connections_one_default "
    "ON calendar_connections (user_id) WHERE is_default_target",
    # Sync status readout: one row per sync attempt (pruned to the latest rows per connection).
    """
    CREATE TABLE IF NOT EXISTS sync_history (
        id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
        user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        connection_id BIGINT REFERENCES calendar_connections(id) ON DELETE SET NULL,
        provider TEXT NOT NULL,
        trigger TEXT NOT NULL DEFAULT 'manual',
        started_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
        finished_at TIMESTAMP WITHOUT TIME ZONE,
        status TEXT NOT NULL DEFAULT 'ok' CHECK (status IN ('ok', 'partial', 'error')),
        pulled INTEGER NOT NULL DEFAULT 0,
        pushed INTEGER NOT NULL DEFAULT 0,
        deleted INTEGER NOT NULL DEFAULT 0,
        conflicts INTEGER NOT NULL DEFAULT 0,
        error TEXT,
        duration_ms INTEGER
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_sync_history_user_time ON sync_history (user_id, started_at DESC)",
    # Private read-only .ics feed. Only a hash is indexed; the token itself is encrypted so
    # the owner can see/copy their URL again. Regenerating replaces both.
    """
    CREATE TABLE IF NOT EXISTS calendar_feeds (
        user_id BIGINT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
        token_hash TEXT NOT NULL UNIQUE,
        token_enc TEXT NOT NULL,
        created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
        rotated_at TIMESTAMP WITHOUT TIME ZONE,
        last_accessed_at TIMESTAMP WITHOUT TIME ZONE
    )
    """,
    # Per-event sync state.
    "ALTER TABLE events ADD COLUMN IF NOT EXISTS provider TEXT NOT NULL DEFAULT 'local'",
    "ALTER TABLE events ADD COLUMN IF NOT EXISTS connection_id BIGINT "
    "REFERENCES calendar_connections(id) ON DELETE SET NULL",
    "ALTER TABLE events ADD COLUMN IF NOT EXISTS external_id TEXT",
    "ALTER TABLE events ADD COLUMN IF NOT EXISTS etag TEXT",
    "ALTER TABLE events ADD COLUMN IF NOT EXISTS sync_status TEXT NOT NULL DEFAULT 'local'",
    "ALTER TABLE events ADD COLUMN IF NOT EXISTS last_synced_at TIMESTAMP WITHOUT TIME ZONE",
    "ALTER TABLE events ADD COLUMN IF NOT EXISTS deleted_at TIMESTAMP WITHOUT TIME ZONE",
    "ALTER TABLE events ADD COLUMN IF NOT EXISTS local_modified_at TIMESTAMP WITHOUT TIME ZONE",
    "ALTER TABLE events ADD COLUMN IF NOT EXISTS remote_modified_at TIMESTAMP WITHOUT TIME ZONE",
    "ALTER TABLE events ADD COLUMN IF NOT EXISTS sync_error TEXT",
    "ALTER TABLE events ADD COLUMN IF NOT EXISTS conflict_note TEXT",
    # Free/busy as the provider reports it ('opaque' = busy, 'transparent' = free). Pulled from
    # Google transparency, Microsoft showAs and ICS TRANSP; the study scheduler skips free events.
    "ALTER TABLE events ADD COLUMN IF NOT EXISTS transparency TEXT NOT NULL DEFAULT 'opaque'",
    """
    DO $$
    BEGIN
        IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'events_sync_status_check') THEN
            ALTER TABLE events ADD CONSTRAINT events_sync_status_check
                CHECK (sync_status IN ('local', 'synced', 'pending', 'error', 'conflict'));
        END IF;
    END $$
    """,
    # DB-level de-duplication: one local row per remote item per connection.
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_events_connection_external "
    "ON events (connection_id, external_id) "
    "WHERE connection_id IS NOT NULL AND external_id IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_events_pending ON events (user_id) WHERE sync_status IN ('pending', 'error')",
)

_CALENDAR_EVENT_COLUMNS = {
    "provider", "connection_id", "external_id", "etag", "sync_status", "last_synced_at",
    "deleted_at", "local_modified_at", "remote_modified_at", "sync_error", "conflict_note",
    "transparency",
}
_calendar_schema_ready = False


def _calendar_schema_complete(connection) -> bool:
    """Catalog-only check (no table locks): every table, event column and constraint exists."""
    tables = {
        row["table_name"] for row in connection.execute(
            """SELECT table_name FROM information_schema.tables
                WHERE table_schema = current_schema()
                  AND table_name IN ('calendar_connections', 'sync_history', 'calendar_feeds')"""
        ).fetchall()
    }
    columns = {
        row["column_name"] for row in connection.execute(
            """SELECT column_name FROM information_schema.columns
                WHERE table_schema = current_schema() AND table_name = 'events'"""
        ).fetchall()
    }
    constraint = connection.execute(
        "SELECT 1 FROM pg_constraint WHERE conname = 'events_sync_status_check'"
    ).fetchone()
    return (len(tables) == 3 and _CALENDAR_EVENT_COLUMNS <= columns and constraint is not None)


def _apply_calendar_schema(connection) -> None:
    for statement in CALENDAR_SCHEMA_STATEMENTS:
        connection.execute(statement)


_calendar_lock_id = 741852964


def ensure_calendar_schema() -> None:
    """Apply the calendar-sync migration once per process. See ensure_onboarding_schema for
    why this uses its own connection, a lock-free fast path and a lock_timeout."""
    global _calendar_schema_ready
    if _calendar_schema_ready:
        return
    try:
        with get_pool().connection() as connection:
            if _calendar_schema_complete(connection):
                _calendar_schema_ready = True
                return
            connection.execute("SET LOCAL lock_timeout = '5s'")
            connection.execute(f"SELECT pg_advisory_xact_lock({_calendar_lock_id})")
            _apply_calendar_schema(connection)
        _calendar_schema_ready = True
    except Exception:  # noqa: BLE001
        logging.getLogger("syllabix.db").warning(
            "Could not apply calendar schema (will retry); run `flask init-db`.", exc_info=True
        )


# ---------------------------------------------------------------------------
# Syllabix Intelligence v2: scheduling prefs, prerequisite DAG, chat history, proposals,
# revisions and metrics. Same lock-free, idempotent, lazily applied pattern as the calendar
# migration above (catalog fast path -> lock_timeout -> advisory lock). Additive only.
#
# Not created here on purpose (the calendar migration already has them):
#   * hidden calendars      -> calendar_connections.is_visible
#   * remote event identity -> events.connection_id / external_id / etag / sync_status
#   * update/delete outbox  -> calendar_engine.after_local_change + push_pending
# ---------------------------------------------------------------------------
INTELLIGENCE_SCHEMA_STATEMENTS = (
    # Scheduler-only knobs, one row per user (absent row = defaults). Working hours are NOT
    # here: they live in settings_store (Settings -> AI) so the prompt and optimizer agree.
    """
    CREATE TABLE IF NOT EXISTS user_schedule_prefs (
        user_id BIGINT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
        work_days TEXT NOT NULL DEFAULT '0,1,2,3,4,5,6',
        peak_start TEXT NOT NULL DEFAULT '09:00',
        peak_end TEXT NOT NULL DEFAULT '12:00',
        buffer_minutes INTEGER NOT NULL DEFAULT 15 CHECK (buffer_minutes >= 10),
        block_minutes INTEGER NOT NULL DEFAULT 50 CHECK (block_minutes BETWEEN 15 AND 180),
        max_daily_minutes INTEGER NOT NULL DEFAULT 240 CHECK (max_daily_minutes BETWEEN 30 AND 960),
        horizon_days INTEGER NOT NULL DEFAULT 14 CHECK (horizon_days BETWEEN 1 AND 60),
        semester_start_date DATE,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_events_user_source ON events (user_id, source, is_deleted)",
    "CREATE INDEX IF NOT EXISTS idx_events_user_task ON events (user_id, planner_task_id)",
    # Task metadata.
    "ALTER TABLE planner_tasks ADD COLUMN IF NOT EXISTS difficulty INTEGER NOT NULL DEFAULT 2",
    "ALTER TABLE planner_tasks ADD COLUMN IF NOT EXISTS origin TEXT NOT NULL DEFAULT 'manual'",
    """
    DO $$
    BEGIN
        IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'planner_tasks_difficulty_check') THEN
            ALTER TABLE planner_tasks
                ADD CONSTRAINT planner_tasks_difficulty_check CHECK (difficulty BETWEEN 1 AND 3);
        END IF;
    END $$
    """,
    # Prerequisite DAG (acyclicity is enforced in task_dag.py before every write).
    """
    CREATE TABLE IF NOT EXISTS task_dependencies (
        user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        task_id BIGINT NOT NULL REFERENCES planner_tasks(id) ON DELETE CASCADE,
        depends_on_task_id BIGINT NOT NULL REFERENCES planner_tasks(id) ON DELETE CASCADE,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        PRIMARY KEY (task_id, depends_on_task_id),
        CHECK (task_id <> depends_on_task_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_task_deps_user ON task_dependencies (user_id)",
    # Persistent Terra chat (follows the student across devices).
    """
    CREATE TABLE IF NOT EXISTS chat_threads (
        id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
        user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        title TEXT NOT NULL DEFAULT 'New conversation',
        is_archived BOOLEAN NOT NULL DEFAULT FALSE,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_chat_threads_user ON chat_threads (user_id, updated_at DESC)",
    """
    CREATE TABLE IF NOT EXISTS chat_messages (
        id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
        thread_id BIGINT NOT NULL REFERENCES chat_threads(id) ON DELETE CASCADE,
        user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
        content TEXT NOT NULL DEFAULT '',
        payload JSONB,
        status TEXT NOT NULL DEFAULT 'complete'
            CHECK (status IN ('complete', 'refused', 'error', 'partial')),
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_chat_messages_thread ON chat_messages (thread_id, id)",
    # Server-held previews (rebalance plans, ingest previews), applied once by id. Also the
    # per-user ledger for the rebalance rate limit; pruned per user on write (intelligence.py).
    """
    CREATE TABLE IF NOT EXISTS ai_proposals (
        id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
        user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        kind TEXT NOT NULL CHECK (kind IN ('rebalance', 'ingest')),
        payload JSONB NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        consumed_at TIMESTAMPTZ
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_ai_proposals_user ON ai_proposals (user_id, kind, created_at DESC)",
    # Conflict-safe revisions (revisions.py). Only tasks and events are snapshotted;
    # task_dependencies rows follow their tasks (they are filtered out while a task is deleted).
    """
    CREATE TABLE IF NOT EXISTS ai_revisions (
        id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
        user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        kind TEXT NOT NULL,
        summary TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'applied'
            CHECK (status IN ('applied', 'undone', 'partially_undone')),
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        reverted_at TIMESTAMPTZ
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_ai_revisions_user ON ai_revisions (user_id, created_at DESC)",
    """
    CREATE TABLE IF NOT EXISTS ai_revision_items (
        id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
        revision_id BIGINT NOT NULL REFERENCES ai_revisions(id) ON DELETE CASCADE,
        entity_type TEXT NOT NULL CHECK (entity_type IN ('task', 'event')),
        entity_id BIGINT NOT NULL,
        action TEXT NOT NULL CHECK (action IN ('create', 'update', 'delete')),
        before_snapshot JSONB,
        after_snapshot JSONB,
        before_checksum TEXT,
        after_checksum TEXT,
        entity_updated_at TIMESTAMP WITHOUT TIME ZONE,
        state TEXT NOT NULL DEFAULT 'applied'
            CHECK (state IN ('applied', 'reverted', 'kept_manual')),
        is_cascade BOOLEAN NOT NULL DEFAULT FALSE
    )
    """,
    # Study blocks that an undo removed together with their task (see revisions.py).
    "ALTER TABLE ai_revision_items ADD COLUMN IF NOT EXISTS is_cascade BOOLEAN NOT NULL DEFAULT FALSE",
    "CREATE INDEX IF NOT EXISTS idx_ai_revision_items_rev ON ai_revision_items (revision_id)",
    # Structured request metrics (ai_request_log stays the AI rate-limit ledger).
    """
    CREATE TABLE IF NOT EXISTS ai_request_metrics (
        id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
        user_id BIGINT REFERENCES users(id) ON DELETE CASCADE,
        endpoint TEXT NOT NULL,
        model TEXT,
        status TEXT NOT NULL,
        error_code TEXT,
        latency_ms INTEGER NOT NULL DEFAULT 0,
        prompt_tokens INTEGER,
        completion_tokens INTEGER,
        total_tokens INTEGER,
        mcts_iterations INTEGER,
        reward_score DOUBLE PRECISION,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_ai_metrics_user_time ON ai_request_metrics (user_id, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_ai_metrics_time ON ai_request_metrics (created_at)",
)
_INTELLIGENCE_TABLES = {
    "user_schedule_prefs", "task_dependencies", "chat_threads", "chat_messages",
    "ai_proposals", "ai_revisions", "ai_revision_items", "ai_request_metrics",
}
_INTELLIGENCE_COLUMNS = {("planner_tasks", "difficulty"), ("planner_tasks", "origin"),
                         ("ai_revision_items", "is_cascade")}
_intelligence_schema_ready = False
_intelligence_lock_id = 741852965


def _intelligence_schema_complete(connection) -> bool:
    """Catalog-only check (no table locks): every v2 table, column and constraint exists."""
    tables = {
        row["table_name"] for row in connection.execute(
            """SELECT table_name FROM information_schema.tables
                WHERE table_schema = current_schema() AND table_name = ANY(%s)""",
            (list(_INTELLIGENCE_TABLES),),
        ).fetchall()
    }
    columns = {
        (row["table_name"], row["column_name"]) for row in connection.execute(
            """SELECT table_name, column_name FROM information_schema.columns
                WHERE table_schema = current_schema() AND column_name = ANY(%s)""",
            ([column for _table, column in _INTELLIGENCE_COLUMNS],),
        ).fetchall()
    }
    constraint = connection.execute(
        "SELECT 1 FROM pg_constraint WHERE conname = 'planner_tasks_difficulty_check'"
    ).fetchone()
    return (_INTELLIGENCE_TABLES <= tables and _INTELLIGENCE_COLUMNS <= columns
            and constraint is not None)


def _apply_intelligence_schema(connection) -> None:
    for statement in INTELLIGENCE_SCHEMA_STATEMENTS:
        connection.execute(statement)


def ensure_intelligence_schema() -> None:
    """Apply the Intelligence v2 migration once per process. See ensure_onboarding_schema
    for why this uses its own connection, a lock-free fast path and a lock_timeout."""
    global _intelligence_schema_ready
    if _intelligence_schema_ready:
        return
    try:
        with get_pool().connection() as connection:
            if _intelligence_schema_complete(connection):
                _intelligence_schema_ready = True
                return
            connection.execute("SET LOCAL lock_timeout = '5s'")
            connection.execute(f"SELECT pg_advisory_xact_lock({_intelligence_lock_id})")
            _apply_intelligence_schema(connection)
        _intelligence_schema_ready = True
    except Exception:  # noqa: BLE001
        logging.getLogger("syllabix.db").warning(
            "Could not apply intelligence schema (will retry); run `flask init-db`.", exc_info=True
        )


# ---------------------------------------------------------------------------
# Versioned SQL migrations (backend/migrations/NNNN_name.sql), applied in order and recorded in
# schema_migrations. Same pattern as the migrations above: lock-free fast path, then
# lock_timeout + advisory lock, all in one transaction. Applied by `flask init-db` and lazily
# from the before_request hook.
# ---------------------------------------------------------------------------
_MIGRATIONS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "migrations")
_sql_migrations_ready = False
_sql_migration_lock_id = 741852966


def _migration_files():
    import re
    if not os.path.isdir(_MIGRATIONS_DIR):
        return []
    names = sorted(n for n in os.listdir(_MIGRATIONS_DIR) if re.fullmatch(r"\d{4}_[a-z0-9_]+\.sql", n))
    return [(n[:-4], os.path.join(_MIGRATIONS_DIR, n)) for n in names]


def _applied_migrations(connection):
    exists = connection.execute("SELECT to_regclass('public.schema_migrations') AS t").fetchone()["t"]
    if not exists:
        return set()
    return {r["version"] for r in connection.execute("SELECT version FROM schema_migrations").fetchall()}


def apply_sql_migrations(connection) -> list:
    """Apply pending migrations on ``connection`` (caller holds the advisory lock). Returns the
    versions applied."""
    connection.execute(
        """CREATE TABLE IF NOT EXISTS schema_migrations (
               version TEXT PRIMARY KEY,
               applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
           )"""
    )
    done = _applied_migrations(connection)
    applied = []
    for version, path in _migration_files():
        if version in done:
            continue
        with open(path, encoding="utf-8") as fh:
            connection.execute(fh.read())     # no parameters: psycopg 3 runs the whole script
        connection.execute("INSERT INTO schema_migrations (version) VALUES (%s)", (version,))
        applied.append(version)
    return applied


def ensure_sql_migrations() -> None:
    global _sql_migrations_ready
    if _sql_migrations_ready:
        return
    try:
        with get_pool().connection() as connection:
            files = _migration_files()
            if {v for v, _ in files} <= _applied_migrations(connection):
                _sql_migrations_ready = True
                return
            connection.execute("SET LOCAL lock_timeout = '5s'")
            connection.execute(f"SELECT pg_advisory_xact_lock({_sql_migration_lock_id})")
            apply_sql_migrations(connection)
        _sql_migrations_ready = True
    except Exception:  # noqa: BLE001
        logging.getLogger("syllabix.db").warning(
            "Could not apply SQL migrations (will retry); run `flask init-db`.", exc_info=True
        )


def _create_schema(connection) -> None:
    """Create every table and index required by the current backend."""
    statements = (
        """
        CREATE TABLE IF NOT EXISTS users (
            id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
            username TEXT NOT NULL UNIQUE,
            email TEXT UNIQUE,
            password_hash TEXT NOT NULL,
            display_name TEXT,
            default_focus_mins INTEGER NOT NULL DEFAULT 25,
            break_mins INTEGER NOT NULL DEFAULT 5,
            ai_tone TEXT NOT NULL DEFAULT 'balanced'
                CHECK (ai_tone IN ('supportive', 'balanced', 'strict')),
            timezone TEXT NOT NULL DEFAULT 'UTC',
            focus_notes TEXT,
            created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS planner_tasks (
            id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
            user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            username TEXT,
            parent_id BIGINT REFERENCES planner_tasks(id) ON DELETE CASCADE,
            title TEXT NOT NULL,
            subject TEXT NOT NULL DEFAULT 'General',
            due_date TEXT,
            due_time TEXT,
            estimated_minutes INTEGER NOT NULL DEFAULT 30
                CHECK (estimated_minutes > 0),
            priority INTEGER NOT NULL DEFAULT 2 CHECK (priority IN (1, 2, 3)),
            notes TEXT,
            completed INTEGER NOT NULL DEFAULT 0 CHECK (completed IN (0, 1)),
            completed_at TIMESTAMP WITHOUT TIME ZONE,
            is_deleted INTEGER NOT NULL DEFAULT 0 CHECK (is_deleted IN (0, 1)),
            created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS focus_sessions (
            id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
            user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            task_id BIGINT REFERENCES planner_tasks(id) ON DELETE SET NULL,
            started_at TIMESTAMP WITHOUT TIME ZONE,
            paused_at TIMESTAMP WITHOUT TIME ZONE,
            completed_at TIMESTAMP WITHOUT TIME ZONE,
            duration_minutes INTEGER NOT NULL DEFAULT 0 CHECK (duration_minutes >= 0),
            status TEXT NOT NULL DEFAULT 'active'
                CHECK (status IN ('active', 'completed', 'abandoned')),
            mode TEXT NOT NULL DEFAULT 'pomodoro',
            note TEXT,
            total_paused_seconds INTEGER NOT NULL DEFAULT 0
                CHECK (total_paused_seconds >= 0)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS events (
            id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
            user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            username TEXT,
            planner_task_id BIGINT REFERENCES planner_tasks(id) ON DELETE SET NULL,
            title TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            location TEXT NOT NULL DEFAULT '',
            category TEXT NOT NULL DEFAULT 'General',
            start_time TEXT NOT NULL,
            end_time TEXT NOT NULL,
            is_all_day INTEGER NOT NULL DEFAULT 0 CHECK (is_all_day IN (0, 1)),
            source TEXT NOT NULL DEFAULT 'calendar',
            google_event_id TEXT,
            is_deleted INTEGER NOT NULL DEFAULT 0 CHECK (is_deleted IN (0, 1)),
            created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS google_calendar_accounts (
            id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
            user_id BIGINT NOT NULL UNIQUE REFERENCES users(id) ON DELETE CASCADE,
            access_token TEXT NOT NULL,
            refresh_token TEXT,
            token_expiry TIMESTAMP WITHOUT TIME ZONE,
            google_calendar_id TEXT NOT NULL DEFAULT 'primary',
            last_synced_at TIMESTAMP WITHOUT TIME ZONE,
            created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS newsletter_subscribers (
            id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
            email TEXT NOT NULL UNIQUE,
            subscribed_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS achievements (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            description TEXT NOT NULL,
            icon TEXT NOT NULL,
            requirement_type TEXT NOT NULL,
            requirement_value INTEGER NOT NULL CHECK (requirement_value > 0)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS user_achievements (
            id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
            user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            achievement_id TEXT NOT NULL REFERENCES achievements(id) ON DELETE CASCADE,
            earned_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (user_id, achievement_id)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS ai_request_log (
            id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
            user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            requested_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """,
        # Per-user settings (see settings_store.py) and "sign out other devices".
        "ALTER TABLE users "
        "ADD COLUMN IF NOT EXISTS preferences JSONB NOT NULL DEFAULT '{}'::jsonb",
        "ALTER TABLE users "
        "ADD COLUMN IF NOT EXISTS session_version INTEGER NOT NULL DEFAULT 0",
        *AUTH_SCHEMA_STATEMENTS,
        # Planned length lets the server cap forgotten/stale sessions.
        "ALTER TABLE focus_sessions "
        "ADD COLUMN IF NOT EXISTS planned_minutes INTEGER",
        # Clean up duplicate active sessions before enforcing one per user.
        """
        UPDATE focus_sessions
           SET status = 'abandoned',
               completed_at = COALESCE(completed_at, CURRENT_TIMESTAMP),
               paused_at = NULL
         WHERE status = 'active'
           AND id NOT IN (
               SELECT MAX(id) FROM focus_sessions
                WHERE status = 'active' GROUP BY user_id
           )
        """,
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_focus_sessions_one_active "
        "ON focus_sessions (user_id) WHERE status = 'active'",
        "CREATE INDEX IF NOT EXISTS idx_planner_tasks_user_active "
        "ON planner_tasks (user_id, is_deleted, completed)",
        "CREATE INDEX IF NOT EXISTS idx_planner_tasks_user_due "
        "ON planner_tasks (user_id, due_date, due_time)",
        "CREATE INDEX IF NOT EXISTS idx_planner_tasks_parent "
        "ON planner_tasks (parent_id)",
        "CREATE INDEX IF NOT EXISTS idx_focus_sessions_user_status "
        "ON focus_sessions (user_id, status, completed_at)",
        "CREATE INDEX IF NOT EXISTS idx_events_user_time "
        "ON events (user_id, start_time, end_time)",
        "CREATE INDEX IF NOT EXISTS idx_events_google_id "
        "ON events (user_id, google_event_id)",
        "CREATE INDEX IF NOT EXISTS idx_ai_request_log_user_time "
        "ON ai_request_log (user_id, requested_at DESC)",
    )

    for statement in statements:
        connection.execute(statement)
    _apply_onboarding_schema(connection)
    _apply_calendar_schema(connection)
    _apply_intelligence_schema(connection)


def init_db() -> None:
    """Create the complete schema and seed canonical achievements."""
    pool = get_pool()
    with pool.connection() as connection:
        # Prevent concurrent application workers from initializing at once.
        connection.execute("SELECT pg_advisory_xact_lock(741852963)")
        _create_schema(connection)
        insert_achievements(connection)
    ensure_sql_migrations()


def insert_achievements(conn) -> None:
    """Insert or refresh the canonical achievement definitions."""
    achievements = [
        ("first_session", "First Step", "Complete your first focus session", "🎉", "sessions", 1),
        ("sessions_5", "Getting Started", "Complete 5 focus sessions", "📘", "sessions", 5),
        ("sessions_10", "Building Momentum", "Complete 10 focus sessions", "📗", "sessions", 10),
        ("sessions_25", "Dedicated Student", "Complete 25 focus sessions", "📙", "sessions", 25),
        ("sessions_50", "Scholar", "Complete 50 focus sessions", "📚", "sessions", 50),
        ("sessions_75", "Knowledge Seeker", "Complete 75 focus sessions", "🎓", "sessions", 75),
        ("sessions_100", "Master Student", "Complete 100 focus sessions", "🏆", "sessions", 100),
        ("sessions_150", "Focus Veteran", "Complete 150 focus sessions", "🎖️", "sessions", 150),
        ("sessions_200", "Grandmaster", "Complete 200 focus sessions", "👑", "sessions", 200),
        ("sessions_500", "Legendary Scholar", "Complete 500 focus sessions", "🌟", "sessions", 500),
        ("mins_30", "Half Hour Focus", "Log 30 total minutes of focus time", "⏱️", "minutes", 30),
        ("mins_100", "Century Club", "Log 100 total minutes of focus time", "⌚", "minutes", 100),
        ("mins_300", "Time Master", "Log 300 total minutes (5 hours) of focus time", "🕒", "minutes", 300),
        ("mins_600", "Ten Hour Club", "Log 600 total minutes (10 hours) of focus time", "⏳", "minutes", 600),
        ("mins_1200", "Day of Focus", "Log 1,200 total minutes (20 hours) of focus time", "💡", "minutes", 1200),
        ("mins_3000", "Fifty Hours", "Log 3,000 total minutes (50 hours) of focus time", "🎯", "minutes", 3000),
        ("mins_6000", "Centurion", "Log 6,000 total minutes (100 hours) of focus time", "🚀", "minutes", 6000),
        ("mins_12000", "Time Lord", "Log 12,000 total minutes (200 hours) of focus time", "🌌", "minutes", 12000),
        ("mins_30000", "Focus Sage", "Log 30,000 total minutes (500 hours) of focus time", "🧙‍♂️", "minutes", 30000),
        ("mins_60000", "1,000 Hour Master", "Log 60,000 total minutes (1,000 hours) of focus time", "💎", "minutes", 60000),
        ("streak_2", "Duo", "Maintain a 2-day study streak", "🔥", "streak", 2),
        ("streak_3", "Building Habits", "Maintain a 3-day study streak", "🔥", "streak", 3),
        ("streak_7", "Unstoppable", "Maintain a 7-day study streak", "⚡", "streak", 7),
        ("streak_14", "Two Weeks Strong", "Maintain a 14-day study streak", "💪", "streak", 14),
        ("streak_30", "Monthly Consistency", "Maintain a 30-day study streak", "🗓️", "streak", 30),
        ("streak_60", "Iron Will", "Maintain a 60-day study streak", "🛡️", "streak", 60),
        ("streak_100", "Centennial Streak", "Maintain a 100-day study streak", "🌋", "streak", 100),
        ("pomo_1", "Pomodoro Novice", "Complete 1 Pomodoro session", "🍅", "pomodoro", 1),
        ("pomo_10", "Pomodoro Pro", "Complete 10 Pomodoro sessions", "🍅", "pomodoro", 10),
        ("pomo_50", "Pomodoro Master", "Complete 50 Pomodoro sessions", "🍅", "pomodoro", 50),
        ("deep_1", "Deep Thinker", "Complete 1 Deep Work session", "🧠", "deepwork", 1),
        ("deep_10", "Deep Explorer", "Complete 10 Deep Work sessions", "🧠", "deepwork", 10),
        ("quick_10", "Speed Learner", "Complete 10 Quick Burst sessions", "⚡", "quickburst", 10),
        ("exam_10", "Exam Warrior", "Complete 10 Exam Crunch sessions", "📖", "examcrunch", 10),
        ("exam_25", "Exam Conqueror", "Complete 25 Exam Crunch sessions", "🎓", "examcrunch", 25),
        ("daily_60", "Hour of Power", "Log 60+ focus minutes in a single day", "⚡", "dailyminutes", 60),
        ("daily_180", "Marathoner", "Log 180+ focus minutes (3 hrs) in a single day", "🏃", "dailyminutes", 180),
        ("daily_300", "Iron Focus", "Log 300+ focus minutes (5 hrs) in a single day", "🏋️", "dailyminutes", 300),
        ("daily_sessions_5", "High Output", "Complete 5+ focus sessions in a single day", "📊", "dailysessions", 5),
        ("daily_sessions_10", "Session Machine", "Complete 10+ focus sessions in a single day", "🤖", "dailysessions", 10),
        ("early_1", "Early Bird", "Complete a focus session before 8:00 AM", "🌅", "early", 1),
        ("early_5", "Morning Routine", "Complete 5 focus sessions before 8:00 AM", "☕", "early", 5),
        ("night_1", "Night Owl", "Complete a focus session after 10:00 PM", "🌙", "night", 1),
        ("night_5", "Midnight Oil", "Complete 5 focus sessions after 10:00 PM", "🦉", "night", 5),
        ("first_task", "Getting Started", "Create your first task in the planner", "🎯", "tasks", 1),
        ("planner_5", "Task Organizer", "Create 5 active tasks in the planner", "📋", "tasks", 5),
        ("planner_pro", "Master Planner", "Create 10 active tasks in the planner", "📑", "tasks", 10),
        ("planner_50", "Planner Overlord", "Create 50 active tasks in the planner", "🗂️", "tasks", 50),
        ("account_1", "Welcome Aboard", "Have an active account for 1 day", "🌱", "account_age", 1),
        ("account_30", "One Month Veteran", "Have an active account for 30 days", "🌳", "account_age", 30),
    ]
    with conn.cursor() as cur:
        cur.executemany(
            """INSERT INTO achievements
               (id, title, description, icon, requirement_type, requirement_value)
               VALUES (%s, %s, %s, %s, %s, %s)
               ON CONFLICT (id) DO UPDATE SET
                   title = EXCLUDED.title,
                   description = EXCLUDED.description,
                   icon = EXCLUDED.icon,
                   requirement_type = EXCLUDED.requirement_type,
                   requirement_value = EXCLUDED.requirement_value""",
            achievements,
        )


def init_app(app) -> None:
    """Register request cleanup with Flask."""
    app.teardown_appcontext(close_db)


def close_pool() -> None:
    """Close the process-wide pool during application shutdown."""
    global _pool
    with _pool_lock:
        pool, _pool = _pool, None
    if pool is not None:
        pool.close()


atexit.register(close_pool)     # or every worker that stops waits 20 seconds for the pool's threads

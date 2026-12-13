"""PostgreSQL connection management and versioned schema migrations."""
from __future__ import annotations

import os
from pathlib import Path

import click
from flask import current_app, g
from psycopg.rows import dict_row
from psycopg.pq import TransactionStatus
from psycopg_pool import ConnectionPool

BASE_DIR = Path(__file__).resolve().parent
MIGRATIONS_DIR = BASE_DIR / "migrations"

_pool: ConnectionPool | None = None


def _database_url() -> str:
    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        raise RuntimeError(
            "DATABASE_URL is required. Configure a PostgreSQL connection URL; "
            "SQLite is no longer supported."
        )
    # Render and several providers may supply the legacy postgres:// scheme.
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    return url


def init_pool(*, min_size: int = 1, max_size: int = 10) -> ConnectionPool:
    """Create the process-wide pool once, with dictionary-style rows."""
    global _pool
    if _pool is None:
        _pool = ConnectionPool(
            conninfo=_database_url(),
            min_size=min_size,
            max_size=max_size,
            kwargs={"row_factory": dict_row},
            open=False,
            name="smart-planner-postgres",
        )
        _pool.open(wait=True)
    return _pool


def get_pool() -> ConnectionPool:
    return _pool or init_pool()


def get_db():
    """Return the request-scoped pooled PostgreSQL connection."""
    if "db" not in g:
        g.db = get_pool().getconn()
    return g.db


def close_db(exception=None) -> None:
    """Return the request connection to the pool after clearing open work."""
    connection = g.pop("db", None)
    if connection is None:
        return
    if connection.info.transaction_status != TransactionStatus.IDLE:
        connection.rollback()
    if _pool is not None:
        _pool.putconn(connection)


def _execute_migration(connection, sql: str) -> None:
    """Execute a plain SQL migration statement-by-statement."""
    for statement in sql.split(";"):
        statement = statement.strip()
        if statement:
            connection.execute(statement)


def init_db() -> None:
    """Apply unapplied SQL migrations and seed the canonical achievements."""
    pool = get_pool()
    with pool.connection() as connection:
        # Serialize startup migrations across concurrent Gunicorn workers.
        connection.execute("SELECT pg_advisory_xact_lock(741852963)")
        connection.execute(
            """CREATE TABLE IF NOT EXISTS schema_migrations (
                   version TEXT PRIMARY KEY,
                   applied_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP
               )"""
        )
        for migration_path in sorted(MIGRATIONS_DIR.glob("[0-9][0-9][0-9]_*.sql")):
            version = migration_path.name
            applied = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = %s",
                (version,),
            ).fetchone()
            if applied:
                continue
            _execute_migration(connection, migration_path.read_text(encoding="utf-8"))
            connection.execute(
                "INSERT INTO schema_migrations (version) VALUES (%s)",
                (version,),
            )
        insert_achievements(connection)


def insert_achievements(conn) -> None:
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
    conn.executemany(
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


@click.command("init-db")
def init_db_command() -> None:
    """Apply any pending PostgreSQL schema migrations."""
    init_db()
    click.echo("PostgreSQL schema is up to date.")


def init_app(app) -> None:
    app.teardown_appcontext(close_db)
    app.cli.add_command(init_db_command)


def close_pool() -> None:
    global _pool
    if _pool is not None:
        _pool.close()
        _pool = None

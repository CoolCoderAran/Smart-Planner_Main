from collections import Counter, defaultdict
from datetime import datetime, timezone

import db
import streaks


def unlock(conn, user_id, achievement_id):
    """Grant an achievement idempotently using PostgreSQL ON CONFLICT."""
    conn.execute(
        """INSERT INTO user_achievements (user_id, achievement_id, earned_at)
           VALUES (%s, %s, %s)
           ON CONFLICT (user_id, achievement_id) DO NOTHING""",
        (user_id, achievement_id, datetime.now(timezone.utc).replace(tzinfo=None)),
    )


def _collect_stats(conn, user_id):
    """Gather every metric the achievement rules need with a handful of queries."""
    tz = streaks.get_user_zone(user_id)
    # Sample-week rows (Cycle 4 onboarding) must never earn permanent badges.
    db.ensure_onboarding_schema()

    sessions = conn.execute(
        """SELECT completed_at, duration_minutes, mode
             FROM focus_sessions
            WHERE user_id = %s AND status = 'completed' AND NOT is_sample""",
        (user_id,),
    ).fetchall()

    modes = Counter()
    minutes_by_day = defaultdict(int)
    sessions_by_day = Counter()
    early = night = total_minutes = 0
    study_dates = []

    for row in sessions:
        minutes = row["duration_minutes"] or 0
        total_minutes += minutes
        modes[row["mode"] or "pomodoro"] += 1

        local = streaks.to_local_datetime(row["completed_at"], tz)
        if local is None:
            continue
        day = local.date()
        study_dates.append(day)
        minutes_by_day[day] += minutes
        sessions_by_day[day] += 1
        if local.hour < 8:
            early += 1
        if local.hour >= 22:
            night += 1

    today = datetime.now(tz).date()
    streak = streaks.streaks_from_dates(study_dates, today)

    task_count = conn.execute(
        """SELECT COUNT(*) AS value FROM planner_tasks
            WHERE user_id = %s AND is_deleted = 0 AND parent_id IS NULL AND NOT is_sample""",
        (user_id,),
    ).fetchone()["value"]

    created = conn.execute(
        "SELECT created_at FROM users WHERE id = %s", (user_id,)
    ).fetchone()
    account_age_days = 0
    created_local = streaks.to_local_datetime(created["created_at"], tz) if created else None
    if created_local is not None:
        account_age_days = (today - created_local.date()).days

    return {
        "sessions": len(sessions),
        "minutes": total_minutes,
        "streak": streak["current_streak"],
        "tasks": task_count,
        "early": early,
        "night": night,
        "dailyminutes": max(minutes_by_day.values(), default=0),
        "dailysessions": max(sessions_by_day.values(), default=0),
        "account_age": account_age_days,
        "pomodoro": modes["pomodoro"],
        "deepwork": modes["deepwork"],
        "quickburst": modes["quickburst"],
        "examcrunch": modes["examcrunch"],
    }


def check_achievements(user_id):
    """Evaluate every achievement rule for user_id and unlock earned badges."""
    if not user_id:
        return

    conn = db.get_db()
    try:
        definitions = conn.execute(
            "SELECT id, requirement_type, requirement_value FROM achievements"
        ).fetchall()
        stats = _collect_stats(conn, user_id)

        for row in definitions:
            metric = stats.get(row["requirement_type"])
            if metric is not None and metric >= row["requirement_value"]:
                unlock(conn, user_id, row["id"])

        conn.commit()
    except Exception:
        conn.rollback()
        raise


def get_user_achievements(user_id):
    """Return all achievement definitions with unlocked status and timestamp."""
    rows = db.get_db().execute(
        """SELECT a.id, a.title, a.description, a.icon, ua.earned_at
             FROM achievements a
             LEFT JOIN user_achievements ua
                    ON a.id = ua.achievement_id AND ua.user_id = %s
            ORDER BY (ua.earned_at IS NULL) ASC, ua.earned_at DESC, a.id ASC""",
        (user_id,),
    ).fetchall()

    return [
        {
            "id": row["id"],
            "name": row["title"],
            "desc": row["description"],
            "icon": row["icon"],
            "earned_at": row["earned_at"].isoformat() if row["earned_at"] else None,
            "unlocked": row["earned_at"] is not None,
        }
        for row in rows
    ]





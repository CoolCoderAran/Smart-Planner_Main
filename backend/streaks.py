from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from db import get_db

ONE_DAY = timedelta(days=1)


def get_user_zone(user_id):
    """Return the user's configured timezone, falling back to UTC."""
    row = get_db().execute(
        "SELECT timezone FROM users WHERE id = %s",
        (user_id,),
    ).fetchone()
    try:
        return ZoneInfo(row["timezone"]) if row and row["timezone"] else timezone.utc
    except (ZoneInfoNotFoundError, ValueError):
        return timezone.utc


def to_local_datetime(value, tz):
    """Convert a naive-UTC database timestamp (or ISO string) to a local datetime."""
    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00").replace(" ", "T"))
        except ValueError:
            return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(tz)


def streaks_from_dates(dates, today):
    """Return current/best streaks from an iterable of local study dates."""
    ordered = sorted(set(dates), reverse=True)
    if not ordered:
        return {"current_streak": 0, "best_streak": 0}

    current = 0
    if ordered[0] in (today, today - ONE_DAY):
        current = 1
        for previous in ordered[1:]:
            if ordered[current - 1] - previous == ONE_DAY:
                current += 1
            else:
                break

    best = run = 1
    for newer, older in zip(ordered, ordered[1:]):
        if newer - older == ONE_DAY:
            run += 1
            best = max(best, run)
        else:
            run = 1

    return {"current_streak": current, "best_streak": max(best, current)}


def calculate_streaks(user_id, today=None):
    """Calculate streaks from completed focus sessions, in the user's timezone."""
    tz = get_user_zone(user_id)
    rows = get_db().execute(
        """SELECT completed_at
             FROM focus_sessions
            WHERE user_id = %s
              AND status = 'completed'
              AND completed_at IS NOT NULL""",
        (user_id,),
    ).fetchall()

    dates = []
    for row in rows:
        local = to_local_datetime(row["completed_at"], tz)
        if local is not None:
            dates.append(local.date())

    return streaks_from_dates(dates, today or datetime.now(tz).date())





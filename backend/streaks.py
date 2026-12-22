from datetime import datetime, timedelta

from db import get_db
from timezones import to_local, user_zone

ONE_DAY = timedelta(days=1)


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
    conn = get_db()
    tz = user_zone(conn, user_id)
    rows = conn.execute(
        """SELECT completed_at
             FROM focus_sessions
            WHERE user_id = %s
              AND status = 'completed'
              AND completed_at IS NOT NULL""",
        (user_id,),
    ).fetchall()

    dates = [to_local(row["completed_at"], tz).date() for row in rows]
    return streaks_from_dates(dates, today or datetime.now(tz).date())

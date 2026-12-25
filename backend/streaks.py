"""The one way to count a streak, for every page.

A day counts if focus time was finished on it. One missed day is bridged by a *grace day*, at most once every
``GRACE_WINDOW_DAYS`` (7), so one rough day doesn't wipe weeks of effort. Grace days don't count as study days.
"""
from __future__ import annotations

from datetime import timedelta

from timezones import to_local

GRACE_WINDOW_DAYS = 7


def grace_streak(study_dates, today, window=GRACE_WINDOW_DAYS):
    """Current and best streaks where one missed day is bridged at most once per ``window``
    days. Returns counts of *study* days plus the grace state for the hero card."""
    days = sorted(set(study_dates))
    if not days:
        return {"current": 0, "best": 0, "status": "none", "grace_used": [], "grace_available": True,
                "next_grace": None, "last_study_day": None}

    def can_use(grace, missed):
        return all((missed - g).days >= window for g in grace)

    runs, run = [], None
    for d in days:
        if run is None:
            run = {"start": d, "end": d, "count": 1, "grace": []}
            continue
        gap = (d - run["end"]).days - 1
        missed = run["end"] + timedelta(days=1)
        if gap == 0:
            run.update(end=d, count=run["count"] + 1)
        elif gap == 1 and can_use(run["grace"], missed):
            run["grace"].append(missed)
            run.update(end=d, count=run["count"] + 1)
        else:
            runs.append(run)
            run = {"start": d, "end": d, "count": 1, "grace": []}
    runs.append(run)
    last = runs[-1]
    since = (today - last["end"]).days
    grace = list(last["grace"])
    if since <= 0:
        current, status = last["count"], "active"          # studied today
    elif since == 1:
        current, status = last["count"], "pending"         # study today to extend it
    elif since == 2 and can_use(grace, today - timedelta(days=1)):
        current, status = last["count"], "grace"           # yesterday is covered; study today
        grace.append(today - timedelta(days=1))
    else:
        current, status, grace = 0, "broken", []
    best = max(max(r["count"] for r in runs), current)
    recent = [g for g in grace if (today - g).days < window]
    next_grace = (max(recent) + timedelta(days=window)) if recent else None
    return {"current": current, "best": best, "status": status,
            "grace_used": [g.isoformat() for g in grace if (today - g).days < 28],
            "grace_available": not recent, "next_grace": next_grace.isoformat() if next_grace else None,
            "last_study_day": last["end"].isoformat()}


def of_student(conn, user_id, now):
    """The streak of a student. ``now`` is on their clock."""
    rows = conn.execute(
        """SELECT completed_at FROM focus_sessions
            WHERE user_id = %s AND status = 'completed' AND duration_minutes > 0 AND completed_at IS NOT NULL""", (user_id,)).fetchall()
    return grace_streak([to_local(row["completed_at"], now.tzinfo).date() for row in rows], now.date())

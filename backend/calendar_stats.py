"""Calendar stats for the right-hand drawer: PostgreSQL does the aggregation.

    compute(conn, user_id, now=None) -> dict

Everything respects the student's timezone and week-start preference, hides events from
calendars the student has toggled off, and (deliberately) includes sample events so the
drawer is alive during onboarding.
"""
from __future__ import annotations

from bisect import bisect_left
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import calendar_engine
import dashboard_data
import settings_store
from calendar_providers.base import utc_str

VISIBLE = "(e.connection_id IS NULL OR c.is_visible)"
FROM_VISIBLE = "FROM events e LEFT JOIN calendar_connections c ON c.id = e.connection_id"
MIN_FOCUS_WINDOW_MIN = 45
MAX_WINDOWS = 5


def _hours(minutes):
    return round(minutes / 60, 1)


def _week_bounds(now_local, week_start):
    offset = (now_local.weekday() + (1 if week_start == "sunday" else 0)) % 7
    start = datetime.combine((now_local - timedelta(days=offset)).date(), datetime.min.time(), tzinfo=now_local.tzinfo)
    return start, start + timedelta(days=7)


def _scheduled_hours(conn, user_id, start_dt, end_dt):
    row = conn.execute(
        f"""SELECT COALESCE(SUM(EXTRACT(EPOCH FROM (e.end_time::timestamp - e.start_time::timestamp))) / 3600.0, 0) AS hours,
                   COUNT(*) AS events
              {FROM_VISIBLE}
             WHERE e.user_id = %s AND e.is_deleted = 0 AND e.is_all_day = 0 AND {VISIBLE}
               AND e.start_time >= %s AND e.start_time < %s""",
        (user_id, utc_str(start_dt), utc_str(end_dt))).fetchone()
    return float(row["hours"]), int(row["events"])


def _pairs(events):
    """How many pairs of (start, end) overlap. Sorted: each one overlaps the later ones that start before it ends."""
    starts = [start for start, _end in events]
    return sum(max(0, bisect_left(starts, end) - position) for position, (_start, end) in enumerate(events, 1))


def _overlaps(conn, user_id, week_start, week_end):
    """Pairs of overlapping events of which at least one starts this week."""
    rows = conn.execute(
        f"""WITH timed AS (
                SELECT e.start_time::timestamp AS starts, e.end_time::timestamp AS ends,
                       e.start_time >= %(from)s AND e.start_time < %(to)s AS this_week
                  {FROM_VISIBLE}
                 WHERE e.user_id = %(user)s AND e.is_deleted = 0 AND e.is_all_day = 0 AND {VISIBLE}
                   AND e.end_time >= %(from)s)
            SELECT * FROM timed WHERE starts <= (SELECT MAX(ends) FROM timed WHERE this_week)
             ORDER BY starts, ends""",
        {"user": user_id, "from": utc_str(week_start), "to": utc_str(week_end)}).fetchall()
    return (_pairs([(r["starts"], r["ends"]) for r in rows])
            - _pairs([(r["starts"], r["ends"]) for r in rows if not r["this_week"]]))


def compute(conn, user_id, now=None):
    user = conn.execute("SELECT timezone FROM users WHERE id = %s", (user_id,)).fetchone()
    try:
        tz = ZoneInfo(user["timezone"] if user and user["timezone"] else "UTC")
    except ZoneInfoNotFoundError:
        tz = timezone.utc
    now = (now or datetime.now(tz)).astimezone(tz)
    prefs = settings_store.get_settings(conn, user_id) or {}
    week_start = "sunday" if prefs.get("week_start") == "sunday" else "monday"
    use_24h = prefs.get("time_format") == "24h"

    # ---- scheduled hours: this week vs last -----------------------------------------------------
    this_start, this_end = _week_bounds(now, week_start)
    last_start = this_start - timedelta(days=7)
    this_hours, this_events = _scheduled_hours(conn, user_id, this_start, this_end)
    last_hours, last_events = _scheduled_hours(conn, user_id, last_start, this_start)
    delta = None if last_hours == 0 else round((this_hours - last_hours) / last_hours * 100)

    # ---- busiest day (PostgreSQL converts to the student's local calendar day) ----------------------
    busiest = conn.execute(
        f"""SELECT ((e.start_time::timestamp AT TIME ZONE 'UTC') AT TIME ZONE %s)::date AS day,
                   SUM(EXTRACT(EPOCH FROM (e.end_time::timestamp - e.start_time::timestamp))) / 3600.0 AS hours
              {FROM_VISIBLE}
             WHERE e.user_id = %s AND e.is_deleted = 0 AND e.is_all_day = 0 AND {VISIBLE}
               AND e.start_time >= %s AND e.start_time < %s
             GROUP BY 1 ORDER BY hours DESC, day LIMIT 1""",
        (getattr(tz, "key", "UTC"), user_id, utc_str(this_start), utc_str(this_end))).fetchone()

    # ---- overlapping (conflicting) events this week -----------------------------------------------------
    overlaps = _overlaps(conn, user_id, this_start, this_end)

    # ---- free focus windows (next 3 days, inside working hours) --------------------------------------------
    work_start = dashboard_data._minutes(prefs.get("work_start"), 8 * 60)
    work_end = dashboard_data._minutes(prefs.get("work_end"), 22 * 60)
    windows = []
    for offset in range(3):
        day = (now + timedelta(days=offset)).date()
        day_start = datetime.combine(day, datetime.min.time(), tzinfo=tz)
        rows = conn.execute(
            f"""SELECT e.start_time, e.end_time {FROM_VISIBLE}
                 WHERE e.user_id = %s AND e.is_deleted = 0 AND e.is_all_day = 0 AND {VISIBLE}
                   AND e.start_time < %s AND e.end_time > %s ORDER BY e.start_time""",
            (user_id, utc_str(day_start + timedelta(days=1)), utc_str(day_start))).fetchall()
        busy = []
        for r in rows:
            s = datetime.strptime(r["start_time"][:19].replace("T", " "), "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).astimezone(tz)
            e = datetime.strptime(r["end_time"][:19].replace("T", " "), "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).astimezone(tz)
            busy.append((max((s - day_start).total_seconds() / 60, work_start), min((e - day_start).total_seconds() / 60, work_end)))
        cursor_min = max(work_start, (now - day_start).total_seconds() / 60 if offset == 0 else work_start)
        for s, e in sorted(busy):
            if s - cursor_min >= MIN_FOCUS_WINDOW_MIN:
                windows.append((day, cursor_min, s))
            cursor_min = max(cursor_min, e)
        if work_end - cursor_min >= MIN_FOCUS_WINDOW_MIN:
            windows.append((day, cursor_min, work_end))
    focus = [{"date": d.isoformat(), "weekday": d.strftime("%a"), "start": dashboard_data.clock(a, use_24h),
              "end": dashboard_data.clock(b, use_24h), "minutes": int(b - a)} for d, a, b in windows]
    focus_longest = sorted(focus, key=lambda w: -w["minutes"])[:MAX_WINDOWS]
    focus_longest.sort(key=lambda w: (w["date"], w["start"]))

    # ---- next 72 hours --------------------------------------------------------------------------------------
    h72, ev72 = _scheduled_hours(conn, user_id, now, now + timedelta(hours=72))
    try:
        tasks = dashboard_data.fetch_active_tasks(conn, user_id)
        workspace = dashboard_data.build(conn, user_id, tz, now, prefs, tasks, show_events=True)
        pressure = {k: workspace["pressure"][k] for k in ("level", "label", "pct", "task_count", "work_hours", "capacity_hours")}
    except Exception:  # noqa: BLE001 - stats must still render without the task model
        conn.rollback()
        pressure = None

    # ---- sync health ------------------------------------------------------------------------------------------
    connections = calendar_engine.list_connections(conn, user_id)
    history = [{
        "provider": r["provider"], "trigger": r["trigger"], "status": r["status"], "pulled": r["pulled"],
        "pushed": r["pushed"], "deleted": r["deleted"], "conflicts": r["conflicts"], "error": r["error"],
        "at": r["started_at"].isoformat() + "Z", "duration_ms": r["duration_ms"],
    } for r in conn.execute("SELECT * FROM sync_history WHERE user_id = %s ORDER BY started_at DESC, id DESC LIMIT 8", (user_id,)).fetchall()]
    sync_counts = conn.execute(
        """SELECT COUNT(*) FILTER (WHERE sync_status = 'pending') AS pending,
                  COUNT(*) FILTER (WHERE sync_status = 'error') AS errors,
                  COUNT(*) FILTER (WHERE sync_status = 'conflict') AS conflicts
             FROM events WHERE user_id = %s AND is_deleted = 0 AND NOT is_sample""", (user_id,)).fetchone()
    problems = [c for c in connections if c["status"] != "connected"]

    return {
        "week": {
            "start": this_start.date().isoformat(), "scheduled_hours": round(this_hours, 1), "events": this_events,
            "last_week_hours": round(last_hours, 1), "last_week_events": last_events, "delta_pct": delta,
        },
        "busiest_day": ({"date": busiest["day"].isoformat(), "weekday": busiest["day"].strftime("%A"),
                         "hours": round(float(busiest["hours"]), 1)} if busiest else None),
        "overlap_conflicts": int(overlaps),
        "focus_windows": focus_longest,
        "focus_free_hours": _hours(sum(w["minutes"] for w in focus)),
        "next_72h": {"scheduled_hours": round(h72, 1), "events": ev72, "pressure": pressure},
        "sync": {
            "connections": len(connections), "problems": len(problems),
            "pending": int(sync_counts["pending"]), "errors": int(sync_counts["errors"]),
            "sync_conflicts": int(sync_counts["conflicts"]),
            "state": "none" if not connections else ("attention" if problems or sync_counts["errors"] else "healthy"),
            "history": history,
        },
    }



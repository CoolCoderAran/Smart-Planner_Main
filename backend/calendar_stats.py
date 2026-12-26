"""Calendar stats for the right-hand drawer: PostgreSQL does the aggregation.

    compute(conn, user_id, now=None) -> dict

Everything respects the student's timezone and week-start preference, hides events from
calendars the student has toggled off, and (deliberately) includes sample events so the
drawer is alive during onboarding.
"""
from __future__ import annotations

from bisect import bisect_left
from datetime import datetime, timedelta

import calendar_engine
import dashboard_data
import settings_store
from timezones import clock_at, minutes_of_day, to_local, user_zone, utc_iso, utc_text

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


def _scheduled_hours(conn, user_id, moments):
    """``[(hours, events)]`` for each stretch between two of these ``moments``. An event over a border counts on both sides, each time
    with the part that lies there."""
    edges = [utc_text(moment) for moment in moments]
    found = {row["n"]: (float(row["hours"]), row["events"]) for row in conn.execute(
        f"""SELECT part.n, COUNT(*) AS events,
                   SUM(EXTRACT(EPOCH FROM (LEAST(e.end_time, part.till)::timestamp - GREATEST(e.start_time, part.since)::timestamp))) / 3600.0 AS hours
              {FROM_VISIBLE}
              JOIN unnest(%s::text[], %s::text[]) WITH ORDINALITY AS part(since, till, n)
                ON e.start_time < part.till AND (e.end_time > part.since OR e.start_time >= part.since)
             WHERE e.user_id = %s AND e.is_deleted = 0 AND e.is_all_day = 0 AND {VISIBLE}
             GROUP BY part.n""",
        (edges[:-1], edges[1:], user_id)).fetchall()}
    return [found.get(n, (0.0, 0)) for n in range(1, len(edges))]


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
        {"user": user_id, "from": utc_text(week_start), "to": utc_text(week_end)}).fetchall()
    return (_pairs([(r["starts"], r["ends"]) for r in rows])
            - _pairs([(r["starts"], r["ends"]) for r in rows if not r["this_week"]]))


def compute(conn, user_id, now=None):
    tz = user_zone(conn, user_id)
    now = (now or datetime.now(tz)).astimezone(tz)
    prefs = settings_store.get_settings(conn, user_id) or {}
    week_start = "sunday" if prefs.get("week_start") == "sunday" else "monday"
    use_24h = prefs.get("time_format") == "24h"

    # ---- scheduled hours: this week vs last -----------------------------------------------------
    this_start, this_end = _week_bounds(now, week_start)
    last_start = this_start - timedelta(days=7)
    (last_hours, last_events), (this_hours, this_events) = _scheduled_hours(conn, user_id, (last_start, this_start, this_end))
    delta = None if last_hours == 0 else round((this_hours - last_hours) / last_hours * 100)

    # ---- busiest day, counted between local midnights: PostgreSQL may not know the name of the student's zone ----
    midnights = [this_start + timedelta(days=i) for i in range(8)]
    by_day = _scheduled_hours(conn, user_id, midnights)
    busiest = max(range(7), key=lambda day: by_day[day][0]) if any(events for _hours_, events in by_day) else None

    # ---- overlapping (conflicting) events this week -----------------------------------------------------
    overlaps = _overlaps(conn, user_id, this_start, this_end)

    # ---- free focus windows (next 3 days, inside working hours) --------------------------------------------
    work_start, work_end = minutes_of_day(prefs["work_start"]), minutes_of_day(prefs["work_end"])
    windows = []
    for offset in range(3):
        day = (now + timedelta(days=offset)).date()
        day_start = datetime.combine(day, datetime.min.time(), tzinfo=tz)
        rows = conn.execute(
            f"""SELECT e.start_time, e.end_time {FROM_VISIBLE}
                 WHERE e.user_id = %s AND e.is_deleted = 0 AND e.is_all_day = 0 AND e.transparency <> 'transparent' AND {VISIBLE}
                   AND e.start_time < %s AND e.end_time > %s ORDER BY e.start_time""",
            (user_id, utc_text(day_start + timedelta(days=1)), utc_text(day_start))).fetchall()
        busy = []
        for r in rows:
            s, e = to_local(r["start_time"], tz), to_local(r["end_time"], tz)
            s, e = max((s - day_start).total_seconds() / 60, work_start), min((e - day_start).total_seconds() / 60, work_end)
            if s < e:                           # it takes some of the working hours (a deadline from another calendar takes no time)
                busy.append((s, e))
        cursor_min = max(work_start, (now - day_start).total_seconds() / 60 if offset == 0 else work_start)
        for s, e in sorted(busy):
            if s - cursor_min >= MIN_FOCUS_WINDOW_MIN:
                windows.append((day, cursor_min, s))
            cursor_min = max(cursor_min, e)
        if work_end - cursor_min >= MIN_FOCUS_WINDOW_MIN:
            windows.append((day, cursor_min, work_end))
    focus = [{"date": d.isoformat(), "weekday": d.strftime("%a"), "start": clock_at(a, use_24h), "end": clock_at(b, use_24h),
              "start_min": int(a), "minutes": int(b - a)} for d, a, b in windows]
    focus_longest = sorted(sorted(focus, key=lambda w: -w["minutes"])[:MAX_WINDOWS], key=lambda w: (w["date"], w["start_min"]))

    # ---- next 72 hours --------------------------------------------------------------------------------------
    h72, ev72 = _scheduled_hours(conn, user_id, (now, now + timedelta(hours=72)))[0]
    try:
        tasks = dashboard_data.fetch_active_tasks(conn, user_id)
        workspace = dashboard_data.build(conn, user_id, tz, now, prefs, tasks)
        pressure = {k: workspace["pressure"][k] for k in ("level", "label", "pct", "task_count", "work_hours", "capacity_hours")}
    except Exception:  # noqa: BLE001 - stats must still render without the task model
        conn.rollback()
        pressure = None

    # ---- sync health ------------------------------------------------------------------------------------------
    connections = calendar_engine.list_connections(conn, user_id)
    history = [{
        "provider": r["provider"], "trigger": r["trigger"], "status": r["status"], "pulled": r["pulled"],
        "pushed": r["pushed"], "deleted": r["deleted"], "conflicts": r["conflicts"], "error": r["error"],
        "at": utc_iso(r["started_at"]), "duration_ms": r["duration_ms"],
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
        "busiest_day": ({"date": midnights[busiest].date().isoformat(), "weekday": midnights[busiest].strftime("%A"),
                         "hours": round(by_day[busiest][0], 1)} if busiest is not None else None),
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



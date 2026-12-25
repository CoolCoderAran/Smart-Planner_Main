"""Data for the unified dashboard workspace.

Everything here is *read-only* and derived from the existing tables
(planner_tasks, events, focus_sessions); no schema changes. The view layer gets
plain dicts and does no arithmetic of its own.

    build(conn, user_id, tz, now, settings, active_tasks) -> dict

Keys returned
    week            7 day dicts (today first) with tasks, events, whole-day events, and the hours that the timeline
                    of that day shows: {hours: [...], height_px, now_px}
    pressure        72-hour deadline pressure summary
    velocity        7-day focus velocity (sparkline bars, trend, goal progress)
    unscheduled     active tasks with no due date (top 5)
    waiting         late tasks that wait behind one line instead of a list of red ones (overdue.py)
"""
from __future__ import annotations

from datetime import datetime, timedelta

import overdue as late_tasks
import trust
from scheduling_data import STUDY_BLOCK_SOURCES, task_deadline
from timezones import clock, day_label, hour_label, minutes_of_day, to_local, utc_text

HOUR_PX = 60            # height of one timeline hour
MIN_EVENT_PX = 26       # keep very short events clickable/legible
MIN_EVENT_MIN = MIN_EVENT_PX + 2        # ... and what they take up like that, in minutes
DAY_MIN = 24 * 60
PRIORITY_LABELS = {1: "high", 2: "medium", 3: "low"}


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------

def _due_label(due, today, use_24h):
    if due is None:
        return "No date"
    if due.date() < today:
        return f"Was due {late_tasks.was_due(due.date(), today)}"
    return f"{day_label(due.date(), today)} · {clock(due, use_24h)}"


def _task_view(task, tz, today, use_24h):
    due = task_deadline(task.get("due_date"), task.get("due_time"), tz)
    return {
        "id": task["id"],
        "title": task["title"],
        "subject": task.get("subject"),
        "estimated_minutes": task.get("estimated_minutes") or 0,
        "priority": task.get("priority") or 2,
        "priority_label": PRIORITY_LABELS.get(task.get("priority"), "medium"),
        "due_date": task.get("due_date"),
        "due_label": _due_label(due, today, use_24h),
        "due_at": due,
    }


def _assign_lanes(events):
    """Side-by-side layout for events that overlap on the screen (each has start_min/end_min). A very short one is drawn taller than
    it is, so the next one may have to move aside although it starts later."""
    cluster, cluster_end = [], -1

    def drawn_until(ev):
        return max(ev["end_min"], ev["start_min"] + MIN_EVENT_MIN)

    def flush(items):
        lanes = []
        for ev in items:
            for i, lane_end in enumerate(lanes):
                if lane_end <= ev["start_min"]:
                    ev["lane"], lanes[i] = i, drawn_until(ev)
                    break
            else:
                ev["lane"] = len(lanes)
                lanes.append(drawn_until(ev))
        for ev in items:
            ev["lanes"] = len(lanes)

    for ev in sorted(events, key=lambda e: (e["start_min"], e["end_min"])):
        if cluster and ev["start_min"] >= cluster_end:
            flush(cluster)
            cluster, cluster_end = [], -1
        cluster.append(ev)
        cluster_end = max(cluster_end, drawn_until(ev))
    if cluster:
        flush(cluster)


def busy_minutes(events, lo, hi):
    """How many of the minutes from ``lo`` to ``hi`` these events take. What overlaps isn't counted twice."""
    total = 0
    for start, end in sorted((max(e["start_min"], lo), min(e["end_min"], hi)) for e in events if e["busy"]):
        if end > max(start, lo):
            total += end - max(start, lo)
            lo = end
    return total


# ---------------------------------------------------------------------------
# events, day by day
# ---------------------------------------------------------------------------

def _events_by_day(conn, user_id, tz, now, days, use_24h):
    """``({day: events with their minutes on that day}, {day: what takes the whole of it})``. An event that goes on after midnight is
    on every day it touches. Calendars that the student has switched off are left out, as on the calendar page."""
    timed, whole = {d: [] for d in days}, {d: [] for d in days}
    begins = [datetime.combine(d, datetime.min.time(), tzinfo=tz) for d in (*days, days[-1] + timedelta(days=1))]
    first, after = utc_text(begins[0]), utc_text(begins[-1])
    rows = conn.execute(
        """SELECT e.id, e.title, e.start_time, e.end_time, e.is_all_day, e.category, e.transparency <> 'transparent' AS busy,
                  CASE WHEN e.source = ANY(%s) THEN e.planner_task_id END AS task_id
             FROM events e LEFT JOIN calendar_connections c ON c.id = e.connection_id
            WHERE e.user_id = %s AND e.is_deleted = 0 AND (c.id IS NULL OR c.is_visible)
              AND ((e.is_all_day = 0 AND e.start_time < %s AND (e.end_time > %s OR e.start_time >= %s))
                   OR (e.is_all_day = 1 AND e.start_time < %s AND e.end_time > %s))
            ORDER BY e.start_time, e.id""",
        (list(STUDY_BLOCK_SOURCES), user_id, after, first, first, begins[-1].date().isoformat(), days[0].isoformat()),
    ).fetchall()
    whys = trust.for_blocks(conn, user_id, tz, now, [
        (row["id"], row["task_id"], to_local(row["start_time"], tz), to_local(row["end_time"], tz))
        for row in rows if row["task_id"] and not row["is_all_day"]])
    for row in rows:
        if row["is_all_day"]:
            try:
                start, end = (datetime.strptime(str(row[k])[:10], "%Y-%m-%d").date() for k in ("start_time", "end_time"))
            except ValueError:
                continue
            for d in days:
                if start <= d < max(end, start + timedelta(days=1)):
                    whole[d].append({"id": row["id"], "title": row["title"], "note": None, "busy": False})
            continue
        start = to_local(row["start_time"], tz)
        end = to_local(row["end_time"], tz) or start
        if start is None:
            continue
        takes_time = end > start                # a deadline from another calendar doesn't: it ends when it starts
        end = end if takes_time else start + timedelta(minutes=30)
        for d, midnight, midnight_after in zip(days, begins, begins[1:]):
            if not (start < midnight_after and end > midnight):
                continue
            goes_on, went_on = end > midnight_after, start < midnight
            if goes_on and went_on:
                whole[d].append({"id": row["id"], "title": row["title"], "note": None, "busy": row["busy"]})
                continue
            until = clock(end, use_24h)
            if goes_on and (end - midnight_after >= timedelta(hours=12)):
                until = f"{end:%a} {until}"
            timed[d].append({
                "id": row["id"], "title": row["title"], "category": row["category"], "why": whys.get(row["id"]),
                "start_min": 0 if went_on else start.hour * 60 + start.minute,
                "end_min": DAY_MIN if goes_on or end == midnight_after else end.hour * 60 + end.minute,
                "went_on": went_on, "busy": row["busy"] and takes_time,
                "when": f"until {until}" if went_on else f"{clock(start, use_24h)} – {until}",
            })
    return timed, whole


def _timeline(events, work_start, work_end, now_min, use_24h):
    """The hours that a day shows: the working hours, wider if something begins earlier or ends later that day."""
    first = min([work_start] + [e["start_min"] for e in events if not e["went_on"]]) // 60
    last = -(-max([work_end] + [e["end_min"] for e in events]) // 60)          # ceil to the hour
    last = min(24, max(last, first + 6))
    first = max(0, min(first, last - 6))
    return {
        "first_min": first * 60,
        "hours": [{"label": hour_label(h, use_24h), "top": (h - first) * HOUR_PX} for h in range(first, last)],
        "height_px": (last - first) * HOUR_PX,
        "now_px": (now_min - first * 60) / 60 * HOUR_PX if now_min is not None and first * 60 <= now_min <= last * 60 else None,
    }


# ---------------------------------------------------------------------------
# shared query
# ---------------------------------------------------------------------------

def fetch_active_tasks(conn, user_id):
    """Top-level, not-completed, not-deleted tasks, soonest first (what the workspace and
    Terra both reason about)."""
    rows = conn.execute(
        """SELECT * FROM planner_tasks
            WHERE user_id = %s AND is_deleted = 0 AND parent_id IS NULL AND completed = 0
            ORDER BY COALESCE(due_date, '9999-12-31') ASC, priority ASC, id ASC""",
        (user_id,),
    ).fetchall()
    return [dict(row) for row in rows]


# ---------------------------------------------------------------------------
# main entry point
# ---------------------------------------------------------------------------

def build(conn, user_id, tz, now, settings, active_tasks):
    use_24h = settings["time_format"] == "24h"
    work_start, work_end = minutes_of_day(settings["work_start"]), minutes_of_day(settings["work_end"])

    today = now.date()
    days = [today + timedelta(days=i) for i in range(7)]
    now_min = now.hour * 60 + now.minute
    timed, whole = _events_by_day(conn, user_id, tz, now, days, use_24h)

    def free_minutes(day, lo, hi):
        """Working time from ``lo`` to ``hi`` that no event takes."""
        lo, hi = max(lo, work_start), min(hi, work_end)
        return 0 if hi <= lo or any(e["busy"] for e in whole[day]) else hi - lo - busy_minutes(timed[day], lo, hi)

    # ---- tasks -----------------------------------------------------------------
    views = [_task_view(t, tz, today, use_24h) for t in active_tasks]
    late = sorted((v for v in views if v["due_at"] and v["due_at"].date() < today), key=lambda v: (v["due_at"], v["priority"]))
    planned = late_tasks.planned_tasks(conn, user_id, now) if late else {}
    waiting_ids = late_tasks.split([{**v, "completed": False} for v in late], today, planned)[1]
    waiting = [v for v in late if v["id"] in waiting_ids]
    overdue = [v for v in late if v["id"] not in waiting_ids and planned.get(v["id"], today) == today]
    by_day = {d: [] for d in days}
    for v in views:
        if v["due_at"] and v["due_at"].date() in by_day:
            by_day[v["due_at"].date()].append(v)
    unscheduled = sorted((v for v in views if not v["due_at"]),
                         key=lambda v: (v["priority"], v["id"]))[:5]

    week = []
    for i, d in enumerate(days):
        timeline = _timeline(timed[d], work_start, work_end, now_min if i == 0 else None, use_24h)
        first_min = timeline["first_min"]
        # What went on since yesterday and is over before the first hour shown stands above the hours.
        early = [e for e in timed[d] if e["went_on"] and e["end_min"] <= first_min]
        evs = [e for e in timed[d] if e not in early]
        _assign_lanes(evs)
        event_views = []
        for e in evs:
            start_min = max(e["start_min"], first_min)
            event_views.append({
                "id": e["id"], "title": e["title"], "category": e["category"], "when": e["when"], "why": e["why"],
                "start_min": e["start_min"], "end_min": e["end_min"],
                "top": round((start_min - first_min) / 60 * HOUR_PX, 1),
                "height": round(max((e["end_min"] - start_min) / 60 * HOUR_PX - 2, MIN_EVENT_PX), 1),
                "left_pct": round(e["lane"] / e["lanes"] * 100, 2),
                "width_pct": round(100 / e["lanes"], 2),
            })
        above = [*whole[d], *({"id": e["id"], "title": e["title"], "note": e["when"]} for e in early)]
        tasks = sorted(by_day[d], key=lambda v: (v["due_at"], v["priority"]))
        est = sum(v["estimated_minutes"] for v in tasks)
        if i == 0:
            est += sum(v["estimated_minutes"] for v in overdue)
        capacity = free_minutes(d, 0, DAY_MIN)
        week.append({
            "date": d.isoformat(),
            "weekday": d.strftime("%a"),
            "day_num": d.day,
            "long_label": d.strftime("%A, %b ") + str(d.day),
            "is_today": i == 0,
            "tasks": tasks,
            "overdue": overdue if i == 0 else [],
            "events": event_views,
            "all_day": above,
            "timeline": timeline,
            "task_count": len(tasks) + (len(overdue) if i == 0 else 0),
            "event_count": len(evs) + len(above),
            "est_minutes": est,
            "load_pct": min(round(est / capacity * 100), 100) if capacity else (100 if est else 0),
        })

    # ---- 72-hour deadline pressure ---------------------------------------------
    horizon = now + timedelta(hours=72)
    due_soon = sorted((v for v in views if v["due_at"] and v["due_at"] <= horizon),
                      key=lambda v: (v["due_at"], v["priority"]))
    work_needed = sum(v["estimated_minutes"] for v in due_soon)
    # From now to the same time three days later: the rest of today, two days, and the first part of the fourth.
    capacity = sum(free_minutes(days[i], now_min if i == 0 else 0, now_min if i == 3 else DAY_MIN) for i in range(4))
    ratio = work_needed / capacity if capacity else (2.0 if work_needed else 0.0)
    pct = round(ratio * 100)
    if ratio < 0.35:
        level, label = "light", "Light"
    elif ratio < 0.70:
        level, label = "steady", "Steady"
    elif ratio < 1.0:
        level, label = "tight", "Tight"
    else:
        level, label = "over", "Overloaded"
    pressure = {
        "level": level, "label": label,
        "pct": pct, "bar_pct": min(pct, 100),
        "task_count": len(due_soon),
        "overdue_count": sum(1 for v in due_soon if v["due_at"].date() < today),
        "work_minutes": work_needed, "work_hours": round(work_needed / 60, 1),
        "capacity_minutes": capacity, "capacity_hours": round(capacity / 60, 1),
        "top": [v for v in due_soon if v["id"] not in waiting_ids][:4],
    }

    # ---- focus velocity (7 days vs the 7 before) -------------------------------
    since = datetime.combine(today - timedelta(days=13), datetime.min.time(), tzinfo=tz)
    sessions = conn.execute(
        """SELECT completed_at, duration_minutes FROM focus_sessions
            WHERE user_id = %s AND status = 'completed' AND completed_at >= %s""",
        (user_id, utc_text(since)),
    ).fetchall()
    per_day = {}
    for s in sessions:
        key = to_local(s["completed_at"], tz).date()
        per_day[key] = per_day.get(key, 0) + (s["duration_minutes"] or 0)
    last7 = [today - timedelta(days=6 - i) for i in range(7)]
    mins = [per_day.get(d, 0) for d in last7]
    prev_total = sum(per_day.get(today - timedelta(days=7 + i), 0) for i in range(7))
    total = sum(mins)
    peak = max(mins) or 1
    goal = int(settings.get("daily_goal_mins") or 120)
    velocity = {
        "bars": [{"label": d.strftime("%a")[0], "minutes": m, "pct": round(m / peak * 100),
                  "is_today": d == today} for d, m in zip(last7, mins)],
        "total": total,
        "avg": round(total / 7),
        "today": mins[-1],
        "goal": goal,
        "goal_pct": min(round(mins[-1] / goal * 100), 100) if goal else 0,
        "delta_pct": round((total - prev_total) / prev_total * 100) if prev_total else None,
        "has_data": total > 0,
    }

    return {
        "week": week,
        "pressure": pressure,
        "velocity": velocity,
        "unscheduled": unscheduled,
        "waiting": waiting,
    }

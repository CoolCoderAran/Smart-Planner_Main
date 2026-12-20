"""Data for the unified dashboard workspace.

Everything here is *read-only* and derived from the existing tables
(planner_tasks, events, focus_sessions); no schema changes. The view layer gets
plain dicts and does no arithmetic of its own.

    build(conn, user_id, tz, now, settings, active_tasks, show_events) -> dict

Keys returned
    week            7 day dicts (today first) with tasks, events, all-day events
    timeline        {hours: [...], height_px, now_px}   shared by every day panel
    pressure        72-hour deadline pressure summary
    velocity        7-day focus velocity (sparkline bars, trend, goal progress)
    readiness       wearable/readiness hook (not connected yet)
    unscheduled     active tasks with no due date (top 5)
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

HOUR_PX = 60            # height of one timeline hour
MIN_EVENT_PX = 26       # keep very short events clickable/legible
DEFAULT_DUE_TIME = "23:59"
PRIORITY_LABELS = {1: "high", 2: "medium", 3: "low"}


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------

def _minutes(hhmm, fallback):
    """'HH:MM' -> minutes since midnight."""
    try:
        h, m = str(hhmm).split(":")[:2]
        return max(0, min(24 * 60, int(h) * 60 + int(m)))
    except (ValueError, TypeError):
        return fallback


def clock(minutes, use_24h):
    """Minutes since midnight -> '3:30 PM' / '15:30'."""
    minutes = int(minutes) % (24 * 60) if minutes != 24 * 60 else 0
    h, m = divmod(minutes, 60)
    if use_24h:
        return f"{h:02d}:{m:02d}"
    suffix = "AM" if h < 12 else "PM"
    return f"{(h % 12) or 12}:{m:02d} {suffix}"


def _hour_label(hour, use_24h):
    if use_24h:
        return f"{hour % 24:02d}:00"
    h = hour % 24
    return f"{(h % 12) or 12} {'AM' if h < 12 else 'PM'}"


def _utc_str(local_dt):
    return local_dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _parse_stamp(raw, tz):
    """Event timestamp ('YYYY-MM-DD HH:MM:SS' UTC or ISO with Z) -> aware local datetime."""
    try:
        parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00").replace(" ", "T"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(tz)


def _due_dt(task, tz):
    """A task's due moment as an aware local datetime, or None when undated."""
    if not task.get("due_date"):
        return None
    try:
        day = datetime.strptime(task["due_date"], "%Y-%m-%d")
        hh, mm = str(task.get("due_time") or DEFAULT_DUE_TIME).split(":")[:2]
        return day.replace(hour=int(hh), minute=int(mm), tzinfo=tz)
    except (TypeError, ValueError):
        return None


def _due_label(task, due, today, use_24h):
    if due is None:
        return "No date"
    when = clock(due.hour * 60 + due.minute, use_24h)
    delta = (due.date() - today).days
    if delta < 0:
        return f"Overdue · {due.strftime('%b')} {due.day}"
    if delta == 0:
        return f"Today · {when}"
    if delta == 1:
        return f"Tomorrow · {when}"
    return f"{due.strftime('%a')} · {when}"


def _task_view(task, tz, today, use_24h):
    due = _due_dt(task, tz)
    return {
        "id": task["id"],
        "title": task["title"],
        "subject": task.get("subject"),
        "estimated_minutes": task.get("estimated_minutes") or 0,
        "priority": task.get("priority") or 2,
        "priority_label": PRIORITY_LABELS.get(task.get("priority"), "medium"),
        "completed": bool(task.get("completed")),
        "due_date": task.get("due_date"),
        "due_label": _due_label(task, due, today, use_24h),
        "due_at": due,
    }


def _assign_lanes(events):
    """Side-by-side layout for overlapping events (each has start_min/end_min)."""
    cluster, cluster_end = [], -1

    def flush(items):
        lanes = []
        for ev in items:
            for i, lane_end in enumerate(lanes):
                if lane_end <= ev["start_min"]:
                    ev["lane"], lanes[i] = i, ev["end_min"]
                    break
            else:
                ev["lane"] = len(lanes)
                lanes.append(ev["end_min"])
        for ev in items:
            ev["lanes"] = len(lanes)

    for ev in sorted(events, key=lambda e: (e["start_min"], e["end_min"])):
        if cluster and ev["start_min"] >= cluster_end:
            flush(cluster)
            cluster, cluster_end = [], -1
        cluster.append(ev)
        cluster_end = max(cluster_end, ev["end_min"])
    if cluster:
        flush(cluster)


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

def build(conn, user_id, tz, now, settings, active_tasks, show_events=True):
    settings = settings or {}
    use_24h = settings.get("time_format") == "24h"
    work_start = _minutes(settings.get("work_start"), 8 * 60)
    work_end = _minutes(settings.get("work_end"), 22 * 60)
    if work_end <= work_start:
        work_start, work_end = 8 * 60, 22 * 60
    workday_min = work_end - work_start

    today = now.date()
    days = [today + timedelta(days=i) for i in range(7)]
    window_start = datetime.combine(days[0], datetime.min.time(), tzinfo=tz)
    window_end = datetime.combine(days[-1] + timedelta(days=1), datetime.min.time(), tzinfo=tz)

    # ---- events for the whole window, one query -------------------------------
    timed, all_day = {d: [] for d in days}, {d: [] for d in days}
    if show_events:
        rows = conn.execute(
            """SELECT id, title, start_time, end_time, is_all_day, category
                 FROM events
                WHERE user_id = %s AND is_deleted = 0
                  AND ((is_all_day = 0 AND start_time >= %s AND start_time < %s)
                       OR (is_all_day = 1 AND start_time < %s AND end_time > %s))
                ORDER BY start_time ASC""",
            (user_id, _utc_str(window_start), _utc_str(window_end),
             window_end.strftime("%Y-%m-%d"), days[0].isoformat()),
        ).fetchall()
        for row in rows:
            if row["is_all_day"]:
                try:
                    first = datetime.strptime(str(row["start_time"])[:10], "%Y-%m-%d").date()
                    last = datetime.strptime(str(row["end_time"])[:10], "%Y-%m-%d").date()
                except ValueError:
                    continue
                for d in days:
                    if first <= d < max(last, first + timedelta(days=1)):
                        all_day[d].append({"id": row["id"], "title": row["title"]})
                continue
            start = _parse_stamp(row["start_time"], tz)
            end = _parse_stamp(row["end_time"], tz) or start
            if start is None or start.date() not in timed:
                continue
            end_min = (end.hour * 60 + end.minute) if end.date() == start.date() else 24 * 60
            start_min = start.hour * 60 + start.minute
            if end_min <= start_min:
                end_min = min(start_min + 30, 24 * 60)
            timed[start.date()].append({
                "id": row["id"], "title": row["title"], "category": row["category"],
                "start_min": start_min, "end_min": end_min,
            })

    # ---- timeline range: working hours, widened so no event is clipped ---------
    starts = [e["start_min"] for evs in timed.values() for e in evs]
    ends = [e["end_min"] for evs in timed.values() for e in evs]
    range_start = min([work_start] + starts) // 60
    range_end = -(-max([work_end] + ends) // 60)          # ceil to the hour
    range_end = min(24, max(range_end, range_start + 6))
    range_start = max(0, min(range_start, range_end - 6))
    height_px = (range_end - range_start) * HOUR_PX
    now_min = now.hour * 60 + now.minute
    now_px = ((now_min - range_start * 60) / 60 * HOUR_PX
              if range_start * 60 <= now_min <= range_end * 60 else None)
    timeline = {
        "hours": [{"label": _hour_label(h, use_24h), "top": (h - range_start) * HOUR_PX}
                  for h in range(range_start, range_end)],
        "height_px": height_px,
        "now_px": now_px,
        "hour_px": HOUR_PX,
    }

    # ---- tasks -----------------------------------------------------------------
    views = [_task_view(t, tz, today, use_24h) for t in active_tasks]
    overdue = sorted((v for v in views if v["due_at"] and v["due_at"].date() < today),
                     key=lambda v: (v["due_at"], v["priority"]))
    by_day = {d: [] for d in days}
    for v in views:
        if v["due_at"] and v["due_at"].date() in by_day:
            by_day[v["due_at"].date()].append(v)
    unscheduled = sorted((v for v in views if not v["due_at"]),
                         key=lambda v: (v["priority"], v["id"]))[:5]

    week = []
    for i, d in enumerate(days):
        evs = timed[d]
        _assign_lanes(evs)
        event_views = []
        for e in evs:
            top = (e["start_min"] - range_start * 60) / 60 * HOUR_PX
            height = max((e["end_min"] - e["start_min"]) / 60 * HOUR_PX - 2, MIN_EVENT_PX)
            event_views.append({
                "id": e["id"], "title": e["title"], "category": e["category"],
                "start_min": e["start_min"], "end_min": e["end_min"],
                "start_label": clock(e["start_min"], use_24h),
                "end_label": clock(e["end_min"], use_24h),
                "top": round(top, 1), "height": round(height, 1),
                "left_pct": round(e["lane"] / e["lanes"] * 100, 2),
                "width_pct": round(100 / e["lanes"], 2),
            })
        tasks = sorted(by_day[d], key=lambda v: (v["due_at"], v["priority"]))
        est = sum(v["estimated_minutes"] for v in tasks)
        if i == 0:
            est += sum(v["estimated_minutes"] for v in overdue)
        event_min = sum(e["end_min"] - e["start_min"] for e in evs)
        capacity = max(workday_min - event_min, 0)
        week.append({
            "date": d.isoformat(),
            "weekday": d.strftime("%a"),
            "day_num": d.day,
            "long_label": d.strftime("%A, %b ") + str(d.day),
            "is_today": i == 0,
            "tasks": tasks,
            "overdue": overdue if i == 0 else [],
            "events": event_views,
            "all_day": all_day[d],
            "task_count": len(tasks) + (len(overdue) if i == 0 else 0),
            "event_count": len(evs) + len(all_day[d]),
            "est_minutes": est,
            "load_pct": min(round(est / capacity * 100), 100) if capacity else (100 if est else 0),
        })

    # ---- 72-hour deadline pressure ---------------------------------------------
    horizon = now + timedelta(hours=72)
    due_soon = sorted((v for v in views if v["due_at"] and v["due_at"] <= horizon),
                      key=lambda v: (v["due_at"], v["priority"]))
    work_needed = sum(v["estimated_minutes"] for v in due_soon)
    capacity = 0
    for i in range(3):
        d = today + timedelta(days=i)
        lo = max(work_start, now_min) if i == 0 else work_start
        capacity += max(work_end - lo, 0)
        capacity -= sum(max(min(e["end_min"], work_end) - max(e["start_min"], lo), 0)
                        for e in timed.get(d, []))
    capacity = max(capacity, 0)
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
        "work_hours": round(work_needed / 60, 1),
        "capacity_hours": round(capacity / 60, 1),
        "top": due_soon[:4],
    }

    # ---- focus velocity (7 days vs the 7 before) -------------------------------
    since = datetime.combine(today - timedelta(days=13), datetime.min.time(), tzinfo=tz)
    sessions = conn.execute(
        """SELECT completed_at, duration_minutes FROM focus_sessions
            WHERE user_id = %s AND status = 'completed' AND completed_at >= %s""",
        (user_id, since.astimezone(timezone.utc).replace(tzinfo=None)),
    ).fetchall()
    per_day = {}
    for s in sessions:
        stamp = s["completed_at"]
        if stamp is None:
            continue
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        key = stamp.astimezone(tz).date()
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

    readiness = {"connected": False, "provider": None, "score": None}

    return {
        "week": week,
        "timeline": timeline,
        "pressure": pressure,
        "velocity": velocity,
        "readiness": readiness,
        "unscheduled": unscheduled,
    }



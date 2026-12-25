"""Data for the unified dashboard workspace.

Everything here is *read-only* and derived from the existing tables
(planner_tasks, events, focus_sessions); no schema changes. The view layer gets
plain dicts and does no arithmetic of its own.

    build(conn, user_id, tz, now, settings, active_tasks, show_events) -> dict
    start_with(conn, user_id, now, settings, active_tasks)             -> the one task to begin with
    parse_context(conn, user_id, active_tasks)                         -> what the add bar has to know to read a line

Keys that build() returns
    week            7 day dicts (today first) with tasks, events, all-day events and the hours that the events take
    pressure        72-hour deadline pressure summary
    velocity        focus in the last 7 days, today's goal and the trend, for Syllabix AI
    unscheduled     active tasks with no due date (top 5)
    waiting         late tasks that wait behind one line instead of a list of red ones (overdue.py)
"""
from __future__ import annotations

from datetime import datetime, timedelta

import overdue as late_tasks
import trust
from scheduling_data import STUDY_BLOCK_SOURCES, dependency_edges, get_prefs, is_appointment, task_deadline, top_level
from timezones import clock, clock_at, hour_label, minutes_of_day, to_local, utc_text

HOUR_PX = 60            # height of one timeline hour
MIN_EVENT_PX = 26       # keep very short events clickable/legible
PRIORITY_LABELS = {1: "high", 2: "medium", 3: "low"}


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------

def _at(due, use_24h, before):
    """The time that something is due, or nothing if it has none of its own (then it is stored as 23:59)."""
    return "" if (due.hour, due.minute) == (23, 59) else before + clock(due, use_24h)


def _due_label(due, today, use_24h):
    if due is None:
        return "No date"
    delta = (due.date() - today).days
    if delta < 0:
        return f"Was due {late_tasks.was_due(due.date(), today)}"
    return (("Today", "Tomorrow")[delta] if delta < 2 else f"{due:%a}") + _at(due, use_24h, " · ")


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


def _timeline(events, use_24h, now_min=None):
    """The hours that a day's events take, from the first to the last one, and the place of each event on them. A day without
    events has none."""
    if not events:
        return None
    _assign_lanes(events)
    first = min(e["start_min"] for e in events) // 60
    after = -(-max(e["end_min"] for e in events) // 60)          # up to the full hour

    def px(minutes):
        return round(minutes / 60 * HOUR_PX, 1)
    for e in events:
        e.update({
            "start_label": clock_at(e["start_min"], use_24h), "end_label": clock_at(e["end_min"], use_24h),
            "top": px(e["start_min"] - first * 60), "height": max(px(e["end_min"] - e["start_min"]) - 2, MIN_EVENT_PX),
            "left_pct": round(e["lane"] / e["lanes"] * 100, 2), "width_pct": round(100 / e["lanes"], 2)})
    return {
        "hours": [{"label": hour_label(h, use_24h), "top": px((h - first) * 60)} for h in range(first, after)],
        "height_px": max(px((after - first) * 60), *(e["top"] + e["height"] for e in events)),
        "now_px": px(now_min - first * 60) if now_min is not None and first * 60 <= now_min <= after * 60 else None,
    }


# ---------------------------------------------------------------------------
# the one task to begin with
# ---------------------------------------------------------------------------

PLANNED_NOW, DUE_TODAY, LATE, PLANNED_TODAY, AHEAD, NO_DATE, FROM_EARLIER = range(7)


def _turn(view, block, waits, now):
    """When a task's turn comes: the smallest is next. ``block``: the start of its next study block, if it has one. ``waits``: it
    is left over from earlier and stays behind the one line for that (overdue.py)."""
    due, today, priority = view["due_at"], now.date(), view["priority"]
    if block and block <= now:
        return PLANNED_NOW, block
    if due and due > now and due.date() == today:
        return DUE_TODAY, due, priority                          # it can still be on time
    if waits:
        return FROM_EARLIER, priority, -due.toordinal()
    if due and due <= now and (not block or block.date() == today):
        return LATE, priority, due                               # and no other day has been found for it
    if block and block.date() == today:
        return PLANNED_TODAY, block
    ahead = [moment.date() for moment in (due, block) if moment and moment.date() > today]
    return (AHEAD, min(ahead), priority) if ahead else (NO_DATE, priority)


def _needed_before(conn, user_id):
    """``{id: ids}``: the open tasks that have to be done before a task, also if it is only their steps that depend on each other."""
    edges = dependency_edges(conn, user_id)
    if not edges:
        return {}
    rows = {r["id"]: r for r in conn.execute(
        "SELECT id, parent_id, completed FROM planner_tasks WHERE user_id = %s AND is_deleted = 0", (user_id,)).fetchall()}
    parents, needs = {i: r["parent_id"] for i, r in rows.items()}, {}
    for task, before in edges:
        if task in rows and before in rows and not rows[before]["completed"]:
            needs.setdefault(top_level(parents, task), []).append(top_level(parents, before))
    return needs


def _due_words(due, now, use_24h):
    """"Due tomorrow, 9:00 PM", "Due Jan 14" or "Was due yesterday"."""
    day, today = due.date(), now.date()
    days = (day - today).days
    if days < 0:
        return f"Was due {late_tasks.was_due(day, today)}"
    name = ("today", "tomorrow")[days] if days < 2 else f"{day:%A}" if days < 7 else late_tasks.short_date(day, today)
    return f"{'Due' if due > now else 'Was due'} {name}{_at(due, use_24h, ', ')}"


def start_with(conn, user_id, now, settings, active_tasks):
    """The one task to begin with and what speaks for it, or None if there is none: ``{id, title, facts}``.

    It is the only recommendation on the dashboard. What the plan says for right now comes first, then what is due today, what
    is late, what is planned for later today, and then the next days. If it needs another task first, that one is shown.
    """
    today, use_24h = now.date(), settings["time_format"] == "24h"
    views = {t["id"]: _task_view(t, now.tzinfo, today, use_24h) for t in active_tasks if not is_appointment(t)}
    if not views:
        return None
    blocks = late_tasks.planned_tasks(conn, user_id, now)
    waiting = late_tasks.split([{**v, "completed": False} for v in views.values()], today, blocks)[1]
    needs = _needed_before(conn, user_id)

    def turn(view):
        return _turn(view, blocks.get(view["id"]), view["id"] in waiting, now)
    first = goal = min(views.values(), key=turn)
    seen = set()
    while first["id"] not in seen:                               # (their steps may need each other in a circle)
        seen.add(first["id"])
        first = min((views[i] for i in needs.get(first["id"], ()) if i in views), key=turn, default=first)
    rank, why = turn(first)[0], ""
    due = min(filter(None, (first["due_at"], goal["due_at"])), default=None)
    if first is not goal:
        why = f"Needed for “{goal['title']}”"
    elif rank in (PLANNED_NOW, PLANNED_TODAY):
        why = f"Planned for {'now' if rank == PLANNED_NOW else clock(blocks[first['id']], use_24h)}"
    when = _due_words(due, now, use_24h) if due else "" if why else "No due date"
    facts = [why, when[:1].lower() + when[1:] if why else when, "" if first["subject"] == "General" else first["subject"],
             f"{first['estimated_minutes']} min"]
    return {"id": first["id"], "title": first["title"], "facts": [fact for fact in facts if fact]}


# ---------------------------------------------------------------------------
# the add bar
# ---------------------------------------------------------------------------

def parse_context(conn, user_id, active_tasks):
    """What static/planner_nlp.js has to know about a student, the same as in the Planner (planner_view.build_view), so that a line
    means the same in both bars: the courses, the open tasks another one can wait for, steps included, and the semester's start."""
    return {
        "courses": sorted({t["subject"] for t in active_tasks if t["subject"]}, key=str.lower),
        "tasks": conn.execute("SELECT id, title FROM planner_tasks WHERE user_id = %s AND is_deleted = 0 AND completed = 0 ORDER BY id",
                              (user_id,)).fetchall(),
        "semester_start": get_prefs(conn, user_id)["semester_start_date"],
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

def build(conn, user_id, tz, now, settings, active_tasks, show_events=True):
    use_24h = settings["time_format"] == "24h"
    work_start, work_end = minutes_of_day(settings["work_start"]), minutes_of_day(settings["work_end"])
    workday_min = work_end - work_start

    today, now_min = now.date(), now.hour * 60 + now.minute
    days = [today + timedelta(days=i) for i in range(7)]
    window_start = datetime.combine(days[0], datetime.min.time(), tzinfo=tz)
    window_end = datetime.combine(days[-1] + timedelta(days=1), datetime.min.time(), tzinfo=tz)

    # ---- events for the whole window, one query -------------------------------
    timed, all_day = {d: [] for d in days}, {d: [] for d in days}
    if show_events:
        rows = conn.execute(
            """SELECT id, title, start_time, end_time, is_all_day, category,
                      CASE WHEN source = ANY(%s) THEN planner_task_id END AS task_id
                 FROM events
                WHERE user_id = %s AND is_deleted = 0
                  AND ((is_all_day = 0 AND start_time >= %s AND start_time < %s)
                       OR (is_all_day = 1 AND start_time < %s AND end_time > %s))
                ORDER BY start_time ASC""",
            (list(STUDY_BLOCK_SOURCES), user_id, utc_text(window_start), utc_text(window_end),
             window_end.strftime("%Y-%m-%d"), days[0].isoformat()),
        ).fetchall()
        whys = trust.for_blocks(conn, user_id, tz, now, [
            (row["id"], row["task_id"], to_local(row["start_time"], tz), to_local(row["end_time"], tz))
            for row in rows if row["task_id"] and not row["is_all_day"]])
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
            start = to_local(row["start_time"], tz)
            end = to_local(row["end_time"], tz) or start
            if start is None or start.date() not in timed:
                continue
            end_min = (end.hour * 60 + end.minute) if end.date() == start.date() else 24 * 60
            start_min = start.hour * 60 + start.minute
            if end_min <= start_min:
                end_min = min(start_min + 30, 24 * 60)
            timed[start.date()].append({
                "id": row["id"], "title": row["title"], "category": row["category"],
                "start_min": start_min, "end_min": end_min, "why": whys.get(row["id"]),
            })

    # ---- tasks -----------------------------------------------------------------
    views = [_task_view(t, tz, today, use_24h) for t in active_tasks]
    late = sorted((v for v in views if v["due_at"] and v["due_at"].date() < today), key=lambda v: (v["due_at"], v["priority"]))
    planned = {i: start.date() for i, start in late_tasks.planned_tasks(conn, user_id, now).items()} if late else {}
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
        evs = timed[d]
        timeline = _timeline(evs, use_24h, now_min if i == 0 else None)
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
            "events": evs,
            "timeline": timeline,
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
        "top": [v for v in due_soon if v["id"] not in waiting_ids][:4],
    }

    # ---- focus in the last 7 days and in the 7 before --------------------------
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
    minutes = [per_day.get(today - timedelta(days=i), 0) for i in range(14)]             # today first
    total, before = sum(minutes[:7]), sum(minutes[7:])
    velocity = {
        "minutes": minutes[:7], "total": total, "avg": round(total / 7), "today": minutes[0],
        "goal": int(settings.get("daily_goal_mins") or 120),
        "delta_pct": round((total - before) / before * 100) if before else None,
        "has_data": total > 0,
    }

    return {
        "week": week,
        "pressure": pressure,
        "velocity": velocity,
        "unscheduled": unscheduled,
        "waiting": waiting,
    }

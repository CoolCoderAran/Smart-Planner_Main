"""Progress, Velocity & Mastery Hub: the numbers behind the Analytics page.

Pure functions over plain data (unit-tested in tests/unit/test_analytics_engine.py) plus one loader,
:func:`build_summary`, that reads PostgreSQL and assembles the page's JSON.

Definitions (shown to students, so kept simple and honest):

* **Focus hours**: credited minutes of completed focus sessions in the range, vs the
  previous range of the same length.
* **Streak**: consecutive study days, with one missed day forgiven a week (streaks.py, for every page).
* **On-time rate**: top-level tasks completed in the range that had a due date, finished
  at or before it.
* **Estimate accuracy**: for top-level tasks completed in the range with an estimate and
  focus time, ``min(actual, estimate) / max(actual, estimate)`` averaged (1.25x or 0.8x both
  score 80%). "Calibrated" uses Syllabix's learned velocity instead of the raw estimate.
* **What's coming up**: the minutes that Rebalance week plans for what is due next (the estimate, corrected by the learned
  velocity, minus what is done), and how many of them have a study block before the deadline, one after it, or none.
* **Energy curve**: per start hour, the telemetry engine's score (completed vs abandoned,
  active vs paused). The peak window is the best 2 consecutive hours with data.
"""
from __future__ import annotations

import csv
import io
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from streaks import grace_streak
from timezones import count, day_label, duration, hour_label, moment_label, parse_utc, to_local, user_zone, week_start

HEATMAP_WEEKS = 12
RANGES = ("7d", "30d", "term", "all")
MIN_ENERGY_SESSIONS = 3
COURSE_LIMIT = 6
DUE_SHOWN = 6
LEFT_OVER = 10          # minutes. Less than that is no study block of its own, so it doesn't count as unplanned
DAY_NAMES = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


@dataclass(frozen=True)
class Session:
    """A finished focus session, times in the student's local timezone."""
    started: datetime
    ended: datetime
    minutes: float                    # credited (completed) or active (abandoned) minutes
    completed: bool
    course: Optional[str] = None      # course key, None for a session with no task
    task_id: Optional[int] = None
    paused_minutes: float = 0.0
    pause_count: int = 0
    calibrated: Optional[int] = None


@dataclass(frozen=True)
class Task:
    """A top-level planner task, times local."""
    id: int
    title: str
    course: str
    estimate: int
    due: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    actual: float = 0.0               # all-time focus minutes on the task and its subtasks
    calibrated: Optional[int] = None  # velocity-calibrated estimate


@dataclass(frozen=True)
class Range:
    key: str
    label: str
    start: date
    end: date
    prev_start: Optional[date]
    prev_end: Optional[date]
    compare_label: Optional[str]

    @property
    def days(self):
        return (self.end - self.start).days + 1

    def contains(self, d):
        return self.start <= d <= self.end

    def in_prev(self, d):
        return self.prev_start is not None and self.prev_start <= d <= self.prev_end


# ---------------------------------------------------------------------------
# Ranges
# ---------------------------------------------------------------------------

def term_start(today, semester_start=None):
    """The saved semester start if it's within the last year, else the academic calendar:
    spring from Jan 1, summer from Jun 1, fall from Aug 15."""
    if semester_start and today - timedelta(days=370) < semester_start <= today:
        return semester_start
    if (today.month, today.day) >= (8, 15):
        return date(today.year, 8, 15)
    if today.month >= 6:
        return date(today.year, 6, 1)
    return date(today.year, 1, 1)


def resolve_range(key, today, semester_start=None, first_day=None):
    key = key if key in RANGES else "7d"
    if key in ("7d", "30d"):
        n = 7 if key == "7d" else 30
        start = today - timedelta(days=n - 1)
        return Range(key, f"Last {n} days", start, today, start - timedelta(days=n), start - timedelta(days=1),
                     f"vs previous {n} days")
    if key == "term":
        start = term_start(today, semester_start)
        n = (today - start).days + 1
        label = f"This term (since {start.strftime('%b')} {start.day})"
        return Range(key, label, start, today, start - timedelta(days=n), start - timedelta(days=1), "vs the same span before")
    start = min(first_day, today) if first_day else today
    return Range(key, "All time", start, today, None, None, None)


def pct_delta(current, previous):
    """Percent change, or None when there's nothing to compare with."""
    if not previous:
        return None
    return int(round((current - previous) / previous * 100))


# ---------------------------------------------------------------------------
# KPIs
# ---------------------------------------------------------------------------

def _closeness(actual, estimate):
    return min(actual, estimate) / max(actual, estimate)


def on_time(tasks, in_window):
    done = [t for t in tasks if t.completed_at and t.due and in_window(t.completed_at.date())]
    hits = sum(1 for t in done if t.completed_at <= t.due)
    return {"on_time": hits, "total": len(done), "rate": round(hits / len(done) * 100) if done else None}


def estimate_accuracy(tasks, in_window):
    done = [t for t in tasks if t.completed_at and in_window(t.completed_at.date()) and t.estimate and t.actual > 0]
    raw = [_closeness(t.actual, t.estimate) for t in done]
    cal = [_closeness(t.actual, t.calibrated or t.estimate) for t in done]
    over = sum(1 for t in done if t.actual > t.estimate * 1.1)
    under = sum(1 for t in done if t.actual < t.estimate * 0.9)
    return {"tasks": len(done),
            "raw": round(sum(raw) / len(raw) * 100) if raw else None,
            "calibrated": round(sum(cal) / len(cal) * 100) if cal else None,
            "ran_long": over, "ran_short": under}


def kpis(sessions, tasks, rng, streak):
    def focus(win):
        return sum(s.minutes for s in sessions if s.completed and win(s.ended.date()))
    cur_focus, prev_focus = focus(rng.contains), focus(rng.in_prev)
    cur_ot, prev_ot = on_time(tasks, rng.contains), on_time(tasks, rng.in_prev)
    cur_acc, prev_acc = estimate_accuracy(tasks, rng.contains), estimate_accuracy(tasks, rng.in_prev)
    has_prev = rng.prev_start is not None

    def pts(a, b):
        return None if a is None or b is None else a - b
    return {
        "focus": {"minutes": int(round(cur_focus)), "hours": round(cur_focus / 60, 1),
                  "previous_minutes": int(round(prev_focus)) if has_prev else None,
                  "delta_pct": pct_delta(cur_focus, prev_focus) if has_prev else None,
                  "sessions": sum(1 for s in sessions if s.completed and rng.contains(s.ended.date()))},
        "streak": streak,
        "on_time": dict(cur_ot, delta_pts=pts(cur_ot["rate"], prev_ot["rate"]) if has_prev else None),
        "accuracy": dict(cur_acc, delta_pts=pts(cur_acc["raw"], prev_acc["raw"]) if has_prev else None),
        "compare_label": rng.compare_label,
    }


# ---------------------------------------------------------------------------
# Heatmap
# ---------------------------------------------------------------------------

def heatmap(focus_by_day, tasks_by_day, today, weeks=HEATMAP_WEEKS, week_starts_monday=True):
    """``weeks`` columns of 7 days ending with the current week. Levels 0-4 use the quartiles
    of this student's own non-zero days, so a light week still shows texture."""
    first_weekday = 0 if week_starts_monday else 6
    offset = (today.weekday() - first_weekday) % 7
    start = today - timedelta(days=offset + 7 * (weeks - 1))
    days = [start + timedelta(days=i) for i in range(7 * weeks)]
    values = sorted(v for d in days if d <= today for v in [focus_by_day.get(d, 0)] if v > 0)

    def q(p):            # lower quantile, so this student's best day always reaches level 4
        return values[int(p * (len(values) - 1))] if values else 0
    cuts = (q(0.25), q(0.5), q(0.75))
    cells = []
    for d in days:
        m = int(round(focus_by_day.get(d, 0)))
        level = 0 if m <= 0 else 1 + sum(1 for c in cuts if m > c)
        cells.append({"date": d.isoformat(), "minutes": m, "tasks": int(tasks_by_day.get(d, 0)),
                      "level": min(4, level), "future": d > today})
    active = [d for d in days if d <= today and focus_by_day.get(d, 0) > 0]
    return {"start": start.isoformat(), "weeks": weeks, "week_starts_monday": week_starts_monday, "cells": cells,
            "active_days": len(active), "longest_streak": grace_streak(active, today)["best"], "total_minutes": int(round(sum(focus_by_day.get(d, 0) for d in active))),
            "empty": not active}


# ---------------------------------------------------------------------------
# Energy & peak window
# ---------------------------------------------------------------------------

def window_label(start, end, use_24h=False):
    """``4–6 PM``, ``11 AM–1 PM`` or ``16:00–18:00``"""
    s, e = hour_label(start, use_24h), hour_label(end, use_24h)
    return f"{s[:-3]}–{e}" if s[-2:] == e[-2:] and not use_24h else f"{s}–{e}"


def energy(sessions, now=None, use_24h=False):
    """24 hourly bars: focus minutes started in that hour, plus the efficiency score from the
    telemetry engine (completion and pause rate). ``peak`` is the best 2-hour window."""
    import telemetry_engine
    samples = [telemetry_engine.SessionSample(s.started.hour, s.started.date().isoformat(), s.completed,
                                              min(600.0, s.minutes), min(600.0, s.paused_minutes),
                                              s.ended.astimezone(timezone.utc))
               for s in sessions if s.minutes > 0 or s.paused_minutes > 0]
    profile = telemetry_engine.build_profile([], samples, now=now)
    minutes = [0.0] * 24
    for s in sessions:
        if s.completed:
            minutes[s.started.hour] += s.minutes
    hours = [{"hour": h, "label": hour_label(h, use_24h), "minutes": int(round(minutes[h])),
              "efficiency": profile.energy[h] if profile.energy_samples[h] else None,
              "sessions": profile.energy_samples[h]} for h in range(24)]
    ready = len(samples) >= MIN_ENERGY_SESSIONS
    peak = None
    if ready:
        scored = [x for x in hours if x["efficiency"] is not None]
        pairs = [(hours[h], hours[h + 1]) for h in range(23)
                 if hours[h]["efficiency"] is not None and hours[h + 1]["efficiency"] is not None]
        if pairs:          # prefer a real 2-hour window
            a, b = max(pairs, key=lambda p: ((p[0]["efficiency"] + p[1]["efficiency"]) / 2,
                                             p[0]["minutes"] + p[1]["minutes"], -p[0]["hour"]))
            s, e, eff = a["hour"], b["hour"] + 1, (a["efficiency"] + b["efficiency"]) / 2
        else:
            a = max(scored, key=lambda x: (x["efficiency"], x["minutes"], -x["hour"]))
            s, e, eff = a["hour"], a["hour"] + 1, a["efficiency"]
        peak = {"start": s, "end": e, "label": window_label(s, e, use_24h), "efficiency": round(eff, 2)}
    return {"hours": hours, "peak": peak, "ready": ready, "sessions": len(samples)}


# ---------------------------------------------------------------------------
# Courses & calibration
# ---------------------------------------------------------------------------

def course_insight(name, multiplier, samples):
    """What Syllabix has learned about a course and does about it. The figures of the days shown stand above it: a second one, of all
    the work so far, would look like a mistake."""
    if multiplier is None or samples < 2:
        return None
    if multiplier >= 1.1:
        return f"#{name} usually takes you longer than you think. New plans leave more time for it."
    if multiplier <= 0.9:
        return f"#{name} usually takes you less time than you think. New plans count on that."
    return f"#{name} takes about as long as you think."


def course_breakdown(tasks, sessions, in_window, names, learned):
    """Per course: focus in the range, and estimate vs actual for the tasks worked on in it.
    ``learned``: course key -> (multiplier, samples) from the velocity profile."""
    focus = defaultdict(float)
    touched = defaultdict(set)
    for s in sessions:
        if s.completed and s.course is not None and in_window(s.ended.date()):
            focus[s.course] += s.minutes
            if s.task_id is not None:
                touched[s.course].add(s.task_id)
    est, actual = defaultdict(float), defaultdict(float)
    for t in tasks:
        if t.id in touched[t.course] or (t.completed_at and in_window(t.completed_at.date())):
            est[t.course] += t.estimate or 0
            actual[t.course] += t.actual
    keys = sorted(set(focus) | {k for k in est if actual[k] > 0}, key=lambda k: (-focus[k], -actual[k], k))
    rows = []
    for k in keys[:COURSE_LIMIT]:
        mult, n = learned.get(k, (None, 0))
        ratio = round(actual[k] / est[k], 2) if est[k] and actual[k] else None
        rows.append({"course": k, "name": names.get(k, k), "focus_minutes": int(round(focus[k])),
                     "estimate_minutes": int(round(est[k])), "actual_minutes": int(round(actual[k])),
                     "ratio": ratio, "learned_multiplier": round(mult, 2) if mult else None, "learned_samples": n,
                     "insight": course_insight(names.get(k, k), mult, n)})
    insights = [r["insight"] for r in rows if r["insight"]]
    return {"courses": rows, "insights": insights[:3], "empty": not rows}


# ---------------------------------------------------------------------------
# FSRS retention, weekly goal, weekly wins
# ---------------------------------------------------------------------------

def relative_label(when, now):
    delta = (when - now).total_seconds()
    if delta <= 0:
        return "due now"
    hours = delta / 3600
    if hours < 20:
        return f"in {max(1, round(hours))} h"
    days = round(hours / 24)
    return f"in {days} day{'s' if days != 1 else ''}"


def retention(units, now):
    """``units``: dicts with title, course, retrievability (0-1 or None), next_review_at (aware)."""
    out = []
    for u in units:
        r = u.get("retrievability")
        nxt = u["next_review_at"]
        out.append({"task_id": u["task_id"], "title": u["title"], "course": u.get("course") or "",
                    "retention": round(r * 100) if r is not None else None,
                    "level": None if r is None else "strong" if r >= 0.9 else "ok" if r >= 0.75 else "fading",
                    "next_review": nxt.isoformat(), "next_label": relative_label(nxt, now),
                    "reps": u.get("reps", 0)})
    out.sort(key=lambda x: (x["retention"] is not None, x["retention"] if x["retention"] is not None else 0, x["title"]))
    return {"units": out, "empty": not out,
            "average": round(sum(x["retention"] for x in out if x["retention"] is not None)
                             / max(1, sum(1 for x in out if x["retention"] is not None))) if any(
                x["retention"] is not None for x in out) else None}


def goal_pacing(done_minutes, daily_minutes, today, first, work_days=range(7), since=None):
    """The goal of the week: the daily goal on every study day of it. ``since``: the student's first day; the days before it ask for
    nothing."""
    week = [first + timedelta(days=i) for i in range(7)]
    days = [d for d in week if d.weekday() in work_days and (since is None or d >= since)] or [today]
    daily, done = max(1, int(daily_minutes)), int(round(done_minutes))
    target = daily * len(days)
    pct = min(100, round(done / target * 100))
    expected = daily * (sum(d < today for d in days) + (0.5 if today in days else 0))      # today counts as half done
    if done >= target:
        status, text = "reached", f"Weekly goal reached{f' with {duration(done - target)} to spare' if done > target else ''}. Anything more is a bonus."
    else:
        left = target - done
        per_day = left / max(1, sum(d >= today for d in days))
        status = "on_pace" if done >= expected * 0.9 else "behind"
        lead = "On pace: " if status == "on_pace" else ""
        text = f"{lead}{duration(left)} to go, " + (f"about {duration(per_day)} a day." if per_day <= 2 * daily else "and every session counts.")
    return {"done_minutes": done, "target_minutes": target, "percent": pct, "status": status, "text": text,
            "week_start": first.isoformat()}


def coming_up(specs, blocks, tasks, root_of, now, limit, use_24h=False):
    """What is due in the next seven days, how long it still takes, and whether that is planned in time. ``specs`` and ``blocks`` are
    what Rebalance week works with (scheduling_data.load_inputs), ``tasks`` the top-level tasks to look at, ``root_of``: the task that
    a step belongs to. If nothing is due that soon, it is about what is due next."""
    today, ids, still_open = now.date(), {t.id for t in tasks}, {t.id: t for t in tasks if t.completed_at is None}
    planned = [(tid, start.astimezone(now.tzinfo), end, (end - start).total_seconds() / 60) for tid, start, end in blocks]
    rows = {}
    for spec in specs:
        task = still_open.get(root_of(spec.id))
        if task is None:                                      # of another course, or a review
            continue
        row = rows.setdefault(task.id, {"task": task, "due": task.due, "needed": 0, "unplanned": 0, "late": 0})
        if task.due is None and spec.deadline is not None:    # only its steps have dates
            row["due"] = min(filter(None, (row["due"], spec.deadline)))
        mine = [(end, m) for tid, _start, end, m in planned if tid == spec.id]
        in_time = sum(m for end, m in mine if spec.deadline is None or end <= spec.deadline)
        missing = int(round(spec.remaining_minutes - in_time))
        late = min(missing, int(round(sum(m for _end, m in mine) - in_time)))
        row["needed"] += spec.remaining_minutes
        if missing >= LEFT_OVER:
            row["late"] += late
            row["unplanned"] += missing - late if missing - late >= LEFT_OVER else 0
    dated = sorted((r for r in rows.values() if r["due"] is not None and r["due"] > now), key=lambda r: (r["due"], r["task"].id))
    week = [today + timedelta(days=n) for n in range(7)]
    soon = [r for r in dated if r["due"].date() <= week[-1]]
    shown = soon or dated[:3]

    def due_label(due):
        text = day_label(due.date(), today) if (due.hour, due.minute) == (23, 59) else moment_label(due, today, use_24h)
        return "Due " + (text[0].lower() + text[1:] if text.startswith("To") else text)              # today, tomorrow
    return {
        "days": [{"date": day.isoformat(), "label": day.strftime("%a"),
                  "planned_minutes": int(round(sum(m for tid, start, _end, m in planned if start.date() == day and root_of(tid) in ids))),
                  "due": [r["task"].title for r in dated if r["due"].date() == day]} for day in week],
        "limit_minutes": limit, "this_week": bool(soon), "due": len(shown), "undated": sum(1 for r in rows.values() if r["due"] is None),
        **{f"{key}_minutes": sum(r[key] for r in shown) for key in ("needed", "unplanned", "late")},
        "tasks": [{"id": r["task"].id, "title": r["task"].title, "due_label": due_label(r["due"]), "needed_minutes": r["needed"],
                   "unplanned_minutes": r["unplanned"], "late_minutes": r["late"]} for r in shown[:DUE_SHOWN]],
    }


def weekly_wins(sessions, tasks, today, streak, reviews=0, peak=None):
    """2-3 encouraging, data-backed takeaways from the last 7 days (or starter prompts)."""
    start = today - timedelta(days=6)

    def in_week(d):
        return start <= d <= today
    by_day = defaultdict(float)
    for s in sessions:
        if s.completed and in_week(s.ended.date()):
            by_day[s.ended.date()] += s.minutes
    wins = []
    if by_day:
        best_day, m = max(by_day.items(), key=lambda kv: (kv[1], kv[0]))
        wins.append(f"Your best focus day was {DAY_NAMES[best_day.weekday()]} ({duration(m)}).")
    cleared = [t for t in tasks if t.completed_at and t.due and in_week(t.completed_at.date()) and t.completed_at > t.due]
    if cleared:
        wins.append(f"You finished {count(len(cleared), 'task')} that had been waiting.")
    early = [t for t in tasks if t.completed_at and t.due and in_week(t.completed_at.date()) and t.completed_at <= t.due]
    if len(early) >= 2:
        wins.append(f"{len(early)} tasks finished on or before their deadline.")
    flow = sum(1 for s in sessions if s.completed and in_week(s.ended.date()) and s.minutes >= 25
               and s.pause_count == 0 and s.paused_minutes == 0)
    if flow:
        wins.append(f"{flow} session{'s' if flow != 1 else ''} of 25+ minutes with zero pauses.")
    if streak.get("current", 0) >= 3:
        wins.append(f"{streak['current']}-day streak and counting.")
    if reviews:
        wins.append(f"You kept {count(reviews, 'exam')} fresh in your memory with reviews.")
    if peak and len(wins) < 3:
        wins.append(f"You do your clearest work around {peak['label']}.")
    if wins:
        return {"items": wins[:3], "starter": False}
    return {"starter": True, "items": [
        "Finish one focus session, and your first study day lights up here.",
        "Give a task an estimate: Syllabix learns your real pace from there.",
        "Even 15 minutes counts toward your streak.",
    ]}


# ---------------------------------------------------------------------------
# PostgreSQL loader
# ---------------------------------------------------------------------------


def load(conn, user_id, tz):
    """(sessions, top-level tasks, course display names, first activity date)."""
    import scheduling_data
    import telemetry_engine
    rows = conn.execute(
        """SELECT id, parent_id, title, subject, due_date, due_time, estimated_minutes, completed, completed_at,
                  created_at, calibration_opt_out, origin
             FROM planner_tasks WHERE user_id = %s AND is_deleted = 0""",
        (user_id,),
    ).fetchall()
    rows = [r for r in rows if r["subject"] not in scheduling_data.EXCLUDED_TASK_SUBJECTS and r["origin"] != "google"]
    parents = {r["id"]: r["parent_id"] for r in rows}
    subject_of = {r["id"]: r["subject"] for r in rows}
    names = {}
    for r in rows:
        names.setdefault(telemetry_engine.course_key(r["subject"]), (r["subject"] or "General").strip() or "General")

    sess_rows = conn.execute(
        """SELECT task_id, started_at, completed_at, duration_minutes, status, total_paused_seconds, pause_count,
                  calibrated_minutes
             FROM focus_sessions
            WHERE user_id = %s AND status IN ('completed', 'abandoned') AND completed_at IS NOT NULL
              AND started_at IS NOT NULL""",
        (user_id,),
    ).fetchall()
    sessions, actual = [], defaultdict(float)
    for r in sess_rows:
        start, end = to_local(r["started_at"], tz), to_local(r["completed_at"], tz)
        paused = (r["total_paused_seconds"] or 0) / 60.0
        done = r["status"] == "completed"
        minutes = float(r["duration_minutes"] or 0) if done else max(0.0, (end - start).total_seconds() / 60.0 - paused)
        task_id = r["task_id"] if r["task_id"] in subject_of else None
        course = telemetry_engine.course_key(subject_of[task_id]) if task_id else None
        sessions.append(Session(start, end, min(minutes, 720.0), done, course, task_id, paused,
                                r["pause_count"] or 0, r["calibrated_minutes"]))
        if done and task_id:
            actual[scheduling_data.top_level(parents, task_id)] += minutes

    profile = telemetry_engine.get_profile(conn, user_id, tz=tz)
    tasks = []
    for r in rows:
        if r["parent_id"] is not None:
            continue
        est = int(r["estimated_minutes"] or 0)
        cal = est if r["calibration_opt_out"] else telemetry_engine.calibrate(profile, est, r["subject"])["minutes"]
        tasks.append(Task(r["id"], r["title"], telemetry_engine.course_key(r["subject"]), est,
                          scheduling_data.task_deadline(r["due_date"], r["due_time"], tz),
                          to_local(r["completed_at"], tz) if r["completed"] else None, actual.get(r["id"], 0.0), cal))
    firsts = [s.ended.date() for s in sessions] + [to_local(r["created_at"], tz).date() for r in rows if r["created_at"]]
    return sessions, tasks, names, (min(firsts) if firsts else None), profile


def course_list(sessions, tasks, names):
    minutes, counts = defaultdict(float), defaultdict(int)
    for s in sessions:
        if s.completed and s.course is not None:
            minutes[s.course] += s.minutes
    for t in tasks:
        counts[t.course] += 1
    keys = sorted(set(counts) | set(minutes), key=lambda k: (-minutes[k], -counts[k], k))
    return [{"key": k, "name": names.get(k, k), "focus_minutes": int(round(minutes[k])), "tasks": counts[k]} for k in keys]


def prepare(conn, user_id, range_key="7d", course=None, now=None):
    """Everything the summary and the export share: data loaded once, course filter applied."""
    import scheduling_data
    import telemetry_engine
    tz = user_zone(conn, user_id)
    now = (now or datetime.now(timezone.utc)).astimezone(tz)
    today = now.date()
    all_sessions, all_tasks, names, first_day, profile = load(conn, user_id, tz)
    courses = course_list(all_sessions, all_tasks, names)
    course = telemetry_engine.course_key(course) if course else None
    if course and course not in {c["key"] for c in courses}:
        course = None
    sessions = [s for s in all_sessions if s.course == course] if course else all_sessions
    tasks = [t for t in all_tasks if t.course == course] if course else all_tasks
    prefs = scheduling_data.get_prefs(conn, user_id)
    semester = date.fromisoformat(prefs["semester_start_date"]) if prefs["semester_start_date"] else None
    rng = resolve_range(range_key, today, semester, first_day)
    return {"tz": tz, "now": now, "today": today, "sessions": sessions, "tasks": tasks, "all_sessions": all_sessions,
            "all_tasks": all_tasks, "first_day": first_day, "names": names, "courses": courses, "course": course, "rng": rng,
            "profile": profile, "prefs": prefs}


def build_summary(conn, user_id, range_key="7d", course=None, now=None):
    import fsrs_scheduler
    import scheduling_data
    import settings_store
    import telemetry_engine
    ctx = prepare(conn, user_id, range_key, course, now)
    tz, now, today, rng, profile, prefs = ctx["tz"], ctx["now"], ctx["today"], ctx["rng"], ctx["profile"], ctx["prefs"]
    sessions, tasks, all_sessions, all_tasks = ctx["sessions"], ctx["tasks"], ctx["all_sessions"], ctx["all_tasks"]
    names, courses, course = ctx["names"], ctx["courses"], ctx["course"]
    study_days = [s.ended.date() for s in all_sessions if s.completed and s.minutes > 0]
    streak = grace_streak(study_days, today)

    focus_by_day, tasks_by_day = defaultdict(float), defaultdict(int)
    for s in sessions:
        if s.completed:
            focus_by_day[s.ended.date()] += s.minutes
    for t in tasks:
        if t.completed_at:
            tasks_by_day[t.completed_at.date()] += 1

    settings = settings_store.get_settings(conn, user_id) or {}
    first = week_start(today, settings.get("week_start"))
    work_days = [int(d) for d in str(prefs.get("work_days") or "").split(",") if d.strip()] or range(7)
    week_minutes = sum(s.minutes for s in all_sessions if s.completed and first <= s.ended.date() <= today)

    learned = {k: (seg.multiplier, seg.sample_count) for k, seg in profile.course.items()}
    energy_data = energy([s for s in sessions if rng.contains(s.ended.date())], now=now.astimezone(timezone.utc),
                         use_24h=settings.get("time_format") == "24h")

    units = []
    for row in fsrs_scheduler.list_states(conn, user_id):
        if row["completed"]:
            continue
        key = telemetry_engine.course_key(row["subject"])
        if course and key != course:
            continue
        d = fsrs_scheduler.state_to_dict(row, now.astimezone(timezone.utc))
        units.append({"task_id": row["task_id"], "title": row["title"], "course": names.get(key, row["subject"]),
                      "retrievability": d["retrievability"], "reps": d["reps"],
                      "next_review_at": to_local(row["next_review_at"], tz),
                      "last_reviewed_at": row["last_reviewed_at"]})
    specs, _events, blocks, cfg, _meta = scheduling_data.load_inputs(conn, user_id, now=now, overrides={"horizon_days": 14})
    parents = {r["id"]: r["parent_id"] for r in conn.execute("SELECT id, parent_id FROM planner_tasks WHERE user_id = %s", (user_id,)).fetchall()}

    week_ago = now - timedelta(days=7)
    reviews_week = sum(1 for u in units if u["last_reviewed_at"] and parse_utc(u["last_reviewed_at"]) >= week_ago)

    k = kpis(sessions, tasks, rng, streak)
    k["accuracy"]["global_multiplier"] = round(profile.global_.multiplier, 2) if profile.global_.sample_count else None
    return {
        "range": {"key": rng.key, "label": rng.label, "start": rng.start.isoformat(), "end": rng.end.isoformat(),
                  "days": rng.days, "compare_label": rng.compare_label},
        "course": course,
        "courses": courses,
        "kpis": k,
        "heatmap": heatmap(focus_by_day, tasks_by_day, today, week_starts_monday=first.weekday() == 0),
        "energy": energy_data,
        "calibration": course_breakdown(tasks, sessions, rng.contains, names, learned),
        "retention": retention(units, now),
        "ahead": coming_up(specs, blocks, tasks, lambda tid: scheduling_data.top_level(parents, tid), now, cfg.max_daily_minutes,
                           use_24h=settings.get("time_format") == "24h"),
        "goal": goal_pacing(week_minutes, settings.get("daily_goal_mins") or 120, today, first, work_days, ctx["first_day"] or today),
        "wins": weekly_wins(sessions, tasks, today, streak, reviews_week, energy_data["peak"]),
        "new_account": not all_sessions and not all_tasks,
        "timezone": str(tz),
        "generated_at": now.isoformat(timespec="seconds"),
    }


def export_rows(summary_sessions, summary_tasks, rng):
    """Daily rows for the CSV export: date, focus minutes, sessions, tasks completed."""
    rows = []
    d = rng.start
    focus, count, done = defaultdict(float), defaultdict(int), defaultdict(int)
    for s in summary_sessions:
        if s.completed:
            focus[s.ended.date()] += s.minutes
            count[s.ended.date()] += 1
    for t in summary_tasks:
        if t.completed_at:
            done[t.completed_at.date()] += 1
    while d <= rng.end:
        rows.append({"date": d.isoformat(), "focus_minutes": int(round(focus[d])), "sessions": count[d], "tasks_completed": done[d]})
        d += timedelta(days=1)
    return rows


def to_csv(rows):
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=["date", "focus_minutes", "sessions", "tasks_completed"], lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return buf.getvalue()

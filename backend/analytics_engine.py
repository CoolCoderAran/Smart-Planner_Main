"""Progress, Velocity & Mastery Hub: the numbers behind the Analytics page.

Pure functions over plain data (unit-tested in tests/test_analytics_engine.py) plus one loader,
:func:`build_summary`, that reads PostgreSQL and assembles the page's JSON.

Definitions (shown to students, so kept simple and honest):

* **Focus hours**: credited minutes of completed focus sessions in the range, vs the
  previous range of the same length.
* **Streak**: consecutive study days (a day with a completed session). One missed day is
  bridged by a *grace day* at most once every ``GRACE_WINDOW_DAYS`` (7), so one rough day
  doesn't wipe weeks of effort. Grace days don't count as study days.
* **On-time rate**: top-level tasks completed in the range that had a due date, finished
  at or before it.
* **Estimate accuracy**: for top-level tasks completed in the range with an estimate and
  focus time, ``min(actual, estimate) / max(actual, estimate)`` averaged (1.25x or 0.8x both
  score 80%). "Calibrated" uses Syllabix's learned velocity instead of the raw estimate.
* **Energy curve**: per start hour, the telemetry engine's score (completed vs abandoned,
  active vs paused). The peak window is the best 2 consecutive hours with data.
"""
from __future__ import annotations

import csv
import io
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Dict, List, Optional, Sequence

GRACE_WINDOW_DAYS = 7
HEATMAP_WEEKS = 12
RANGES = ("7d", "30d", "term", "all")
MIN_ENERGY_SESSIONS = 3
COURSE_LIMIT = 6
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
# Streak with grace days
# ---------------------------------------------------------------------------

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


# ---------------------------------------------------------------------------
# KPIs
# ---------------------------------------------------------------------------

def _closeness(actual, estimate):
    if not actual or not estimate:
        return None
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
            "active_days": len(active), "total_minutes": int(round(sum(focus_by_day.get(d, 0) for d in active))),
            "empty": not active}


# ---------------------------------------------------------------------------
# Energy & peak window
# ---------------------------------------------------------------------------

def _hour_label(h):
    h %= 24
    suffix = "AM" if h < 12 else "PM"
    return f"{(h % 12) or 12} {suffix}"


def window_label(start, end):
    s, e = _hour_label(start), _hour_label(end)
    if s[-2:] == e[-2:]:
        return f"{s[:-3]}–{e}"
    return f"{s}–{e}"


def energy(sessions, now=None):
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
    hours = [{"hour": h, "label": _hour_label(h), "minutes": int(round(minutes[h])),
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
        peak = {"start": s, "end": e, "label": window_label(s, e), "efficiency": round(eff, 2)}
    return {"hours": hours, "peak": peak, "ready": ready, "sessions": len(samples)}


# ---------------------------------------------------------------------------
# Courses & calibration
# ---------------------------------------------------------------------------

def _x(m):
    return f"{m:.2f}".rstrip("0").rstrip(".") + "×"


def course_insight(name, multiplier, samples):
    tag = f"#{name}"
    if multiplier is None or samples < 2:
        return None
    if multiplier >= 1.1:
        return f"{tag} takes ~{_x(multiplier)} your estimate. MCTS already sizes its blocks to match."
    if multiplier <= 0.9:
        return f"{tag} runs ~{_x(multiplier)} your estimate. You're quicker than you think."
    return f"{tag} lands right on your estimates."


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
    if when is None:
        return "not scheduled"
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
        nxt = u.get("next_review_at")
        out.append({"task_id": u["task_id"], "title": u["title"], "course": u.get("course") or "",
                    "retention": round(r * 100) if r is not None else None,
                    "level": None if r is None else "strong" if r >= 0.9 else "ok" if r >= 0.75 else "fading",
                    "next_review": nxt.isoformat() if nxt else None, "next_label": relative_label(nxt, now),
                    "reps": u.get("reps", 0)})
    out.sort(key=lambda x: (x["retention"] is not None, x["retention"] if x["retention"] is not None else 0, x["title"]))
    return {"units": out, "empty": not out,
            "average": round(sum(x["retention"] for x in out if x["retention"] is not None)
                             / max(1, sum(1 for x in out if x["retention"] is not None))) if any(
                x["retention"] is not None for x in out) else None}


def human_minutes(m):
    m = int(round(m))
    if m < 60:
        return f"{m} min"
    h, r = divmod(m, 60)
    return f"{h}h {r:02d}m" if r else f"{h}h"


def goal_pacing(done_minutes, target_minutes, today, week_start):
    elapsed = (today - week_start).days + 1               # days so far, including today
    left_days = max(1, 7 - elapsed + 1)
    done, target = int(round(done_minutes)), max(1, int(target_minutes))
    pct = min(100, round(done / target * 100))
    expected = target * (elapsed - 0.5) / 7               # today counts as half done
    if done >= target:
        status, text = "reached", f"Weekly goal reached{f' with {human_minutes(done - target)} to spare' if done > target else ''}. Anything more is a bonus."
    else:
        left = target - done
        per_day = left / left_days
        status = "on_pace" if done >= expected * 0.9 else "behind"
        lead = "On pace: " if status == "on_pace" else ""
        text = f"{lead}{human_minutes(left)} left to hit your weekly goal, about {human_minutes(per_day)} a day."
    return {"done_minutes": done, "target_minutes": target, "percent": pct, "status": status, "text": text,
            "week_start": week_start.isoformat()}


def weekly_wins(sessions, tasks, today, streak, reviews_this_week=0, peak=None):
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
        wins.append(f"Your best focus day was {DAY_NAMES[best_day.weekday()]} ({human_minutes(m)}).")
    cleared = [t for t in tasks if t.completed_at and t.due and in_week(t.completed_at.date()) and t.completed_at > t.due]
    if cleared:
        wins.append(f"You cleared {len(cleared)} overdue task{'s' if len(cleared) != 1 else ''} this week.")
    early = [t for t in tasks if t.completed_at and t.due and in_week(t.completed_at.date()) and t.completed_at <= t.due]
    if len(early) >= 2:
        wins.append(f"{len(early)} tasks finished on or before their deadline.")
    flow = sum(1 for s in sessions if s.completed and in_week(s.ended.date()) and s.minutes >= 25
               and s.pause_count == 0 and s.paused_minutes == 0)
    if flow:
        wins.append(f"{flow} session{'s' if flow != 1 else ''} of 25+ minutes with zero pauses.")
    if streak.get("current", 0) >= 3:
        wins.append(f"{streak['current']}-day streak and counting.")
    if reviews_this_week:
        wins.append(f"You kept {reviews_this_week} memory unit{'s' if reviews_this_week != 1 else ''} fresh with reviews.")
    if peak and len(wins) < 3:
        wins.append(f"You do your clearest work around {peak['label']}.")
    if wins:
        return {"items": wins[:3], "starter": False}
    return {"starter": True, "items": [
        "Finish one focus session to light up your first square on the heatmap.",
        "Give a task an estimate: Syllabix learns your real pace from there.",
        "Even 15 minutes counts toward your streak.",
    ]}


# ---------------------------------------------------------------------------
# PostgreSQL loader
# ---------------------------------------------------------------------------

def _local(value, tz):
    if value is None:
        return None
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00").replace(" ", "T"))
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(tz)


def _deadline(due_date, due_time, tz):
    if not due_date:
        return None
    try:
        d = date.fromisoformat(str(due_date)[:10])
    except ValueError:
        return None
    try:
        hh, mm = (int(x) for x in str(due_time or "23:59")[:5].split(":"))
        t = time(hh, mm)
    except (ValueError, TypeError):
        t = time(23, 59)
    return datetime.combine(d, t, tzinfo=tz)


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
    parent = {r["id"]: r["parent_id"] for r in rows}

    def top(tid):
        seen = set()
        while parent.get(tid) is not None and tid not in seen:
            seen.add(tid)
            tid = parent[tid]
        return tid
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
        start, end = _local(r["started_at"], tz), _local(r["completed_at"], tz)
        paused = (r["total_paused_seconds"] or 0) / 60.0
        done = r["status"] == "completed"
        minutes = float(r["duration_minutes"] or 0) if done else max(0.0, (end - start).total_seconds() / 60.0 - paused)
        task_id = r["task_id"] if r["task_id"] in subject_of else None
        course = telemetry_engine.course_key(subject_of[task_id]) if task_id else None
        sessions.append(Session(start, end, min(minutes, 720.0), done, course, task_id, paused,
                                r["pause_count"] or 0, r["calibrated_minutes"]))
        if done and task_id:
            actual[top(task_id)] += minutes

    profile = telemetry_engine.get_profile(conn, user_id, tz=tz)
    tasks = []
    for r in rows:
        if r["parent_id"] is not None:
            continue
        est = int(r["estimated_minutes"] or 0)
        cal = est if r["calibration_opt_out"] else telemetry_engine.calibrate(profile, est, r["subject"])["minutes"]
        tasks.append(Task(r["id"], r["title"], telemetry_engine.course_key(r["subject"]), est,
                          _deadline(r["due_date"], r["due_time"], tz),
                          _local(r["completed_at"], tz) if r["completed"] else None, actual.get(r["id"], 0.0), cal))
    firsts = [s.ended.date() for s in sessions] + [_local(r["created_at"], tz).date() for r in rows if r["created_at"]]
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
    tz = scheduling_data.user_tz(conn, user_id)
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
    try:
        semester = date.fromisoformat(prefs["semester_start_date"]) if prefs.get("semester_start_date") else None
    except ValueError:
        semester = None
    rng = resolve_range(range_key, today, semester, first_day)
    return {"tz": tz, "now": now, "today": today, "sessions": sessions, "tasks": tasks, "all_sessions": all_sessions,
            "all_tasks": all_tasks, "names": names, "courses": courses, "course": course, "rng": rng,
            "profile": profile, "prefs": prefs}


def build_summary(conn, user_id, range_key="7d", course=None, now=None):
    import fsrs_scheduler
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
    monday = settings.get("week_start", "sunday") == "monday"
    week_start = today - timedelta(days=(today.weekday() - (0 if monday else 6)) % 7)
    work_days = [d for d in str(prefs.get("work_days") or "").split(",") if d.strip()] or list("0123456")
    target = int(settings.get("daily_goal_mins") or 120) * len(work_days)
    week_minutes = sum(s.minutes for s in all_sessions if s.completed and week_start <= s.ended.date() <= today)

    learned = {k: (seg.multiplier, seg.sample_count) for k, seg in profile.course.items()}
    energy_data = energy([s for s in sessions if rng.contains(s.ended.date())], now=now.astimezone(timezone.utc))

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
                      "next_review_at": fsrs_scheduler._aware(row["next_review_at"]).astimezone(tz) if row["next_review_at"] else None,
                      "last_reviewed_at": row["last_reviewed_at"]})
    week_ago = now - timedelta(days=7)
    reviews_week = sum(1 for u in units if u["last_reviewed_at"] and fsrs_scheduler._aware(u["last_reviewed_at"]) >= week_ago)

    k = kpis(sessions, tasks, rng, streak)
    k["accuracy"]["global_multiplier"] = round(profile.global_.multiplier, 2) if profile.global_.sample_count else None
    return {
        "range": {"key": rng.key, "label": rng.label, "start": rng.start.isoformat(), "end": rng.end.isoformat(),
                  "days": rng.days, "compare_label": rng.compare_label},
        "course": course,
        "courses": courses,
        "kpis": k,
        "heatmap": heatmap(focus_by_day, tasks_by_day, today, week_starts_monday=monday),
        "energy": energy_data,
        "calibration": course_breakdown(tasks, sessions, rng.contains, names, learned),
        "retention": retention(units, now),
        "goal": goal_pacing(week_minutes, target, today, week_start),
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

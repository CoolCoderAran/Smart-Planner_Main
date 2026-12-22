"""Sample week seeder (Cycle 4).

Gives a brand-new student a realistic, non-empty week so the Adaptive Schedule canvas,
72-hour deadline pressure and focus velocity panels look alive on day one, then lets them
wipe it in one click.

Every seeded row carries ``is_sample = TRUE`` (planner_tasks, events, focus_sessions) and
``users.has_sample_data`` records that a sample week exists. Clearing deletes ONLY rows
with that marker, so anything the student created themselves is never touched.

    seed_sample_week(user_id, study_mode, conn=None, now=None) -> dict
    clear_sample_data(user_id, conn=None) -> dict
    has_sample_data(conn, user_id) -> bool          (self-healing flag check)

Both mutating functions are atomic: they either finish or change nothing. Pass ``conn``
to run inside a request's connection (the function commits on success); omit it and a
pooled connection is used.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import db

STUDY_MODES = db.STUDY_MODES
DEFAULT_STUDY_MODE = "balanced"
SAMPLE_NOTE = (
    "Sample data. Remove all of it with “Clear sample data & start fresh” on the dashboard."
)

CHEM, CALC, ENGL, HIST, SPAN = (
    "AP Chemistry", "Calculus BC", "English Literature", "US History", "Spanish III",
)


# ---------------------------------------------------------------------------
# The three sample weeks. Offsets are in days from "today" in the student's timezone.
# Tasks: (title, course, day_offset, "HH:MM" or None, est_minutes, priority, completed)
# ---------------------------------------------------------------------------
TASKS = {
    "finals_crunch": [
        ("Lab report revisions",            CHEM, -1, "17:00",  90, 1, False),   # overdue
        ("Chemistry final: study guide",    CHEM,  1, "12:00", 240, 1, False),
        ("Study for Calculus BC final",     CALC,  2, "20:00", 300, 1, False),
        ("US History essay: final draft",   HIST,  2, "23:59", 270, 1, False),
        ("Calculus BC final exam",          CALC,  3, "09:00",  90, 1, False),
        ("Spanish vocabulary review",       SPAN,  3, "18:00",  40, 3, False),
        ("English essay outline",           ENGL,  4, "18:00",  60, 2, False),
        ("Email professor about make-up lab", CHEM, None, None, 15, 2, False),
        ("Calculus practice exam #1",       CALC, -1, "20:00",  90, 1, True),
        ("Chemistry flashcards: unit 6",    CHEM, -2, "19:00",  45, 2, True),
    ],
    "daily_flow": [
        ("Spanish quiz corrections",        SPAN, -1, "18:00",  20, 2, False),   # overdue
        ("Calculus problem set 7.3",        CALC,  0, "21:00",  45, 2, False),
        ("Chemistry pre-lab questions",     CHEM,  1, "08:30",  30, 2, False),
        ("Read English Literature ch. 9",   ENGL,  1, "20:00",  40, 2, False),
        ("Spanish workbook pp. 112-115",    SPAN,  2, "18:00",  30, 3, False),
        ("US History reading notes",        HIST,  2, "21:00",  45, 2, False),
        ("Calculus problem set 7.4",        CALC,  3, "21:00",  45, 2, False),
        ("English reflection journal",      ENGL,  4, "18:00",  30, 3, False),
        ("Chemistry unit 6 quiz prep",      CHEM,  5, "20:00",  60, 1, False),
        ("Calculus problem set 7.2",        CALC, -1, "21:00",  45, 2, True),
        ("US History map worksheet",        HIST, -2, "20:00",  30, 3, True),
    ],
    "balanced": [
        ("Return library book",             "Personal", -1, "17:00", 10, 3, False),  # overdue
        ("Calculus problem set 7.3",        CALC,  1, "21:00",  45, 2, False),
        ("Call family",                     "Personal", 1, "19:30", 15, 3, False),
        ("Chemistry unit 6 quiz prep",      CHEM,  2, "20:00",  60, 1, False),
        ("US History reading notes",        HIST,  2, "21:00",  40, 2, False),
        ("English essay draft",             ENGL,  3, "23:59", 120, 1, False),
        ("Spanish oral practice",           SPAN,  4, "18:00",  30, 3, False),
        ("Plan the weekend + laundry",      "Personal", 5, None, 30, 3, False),
        ("Calculus problem set 7.2",        CALC, -1, "21:00",  45, 2, True),
        ("English reading: ch. 8",          ENGL, -2, "20:00",  40, 2, True),
    ],
}

# Weekday class blocks: (title, course, start "HH:MM", minutes)
CLASSES = [
    (f"{CHEM} (class)", CHEM, "09:00", 50),
    (f"{CALC} (class)", CALC, "10:00", 50),
    (f"{ENGL} (class)", ENGL, "11:00", 50),
    (f"{HIST} (class)", HIST, "13:00", 50),
    (f"{SPAN} (class)", SPAN, "14:00", 50),
]
# Finals week replaces lectures with review sessions.
REVIEW_SESSIONS = [
    (f"{CHEM} final review", CHEM, "09:00", 90),
    (f"{CALC} final review", CALC, "11:00", 90),
    (f"{HIST} final review", HIST, "13:30", 90),
]

# Extra events by mode: (title, category, day_offsets, "HH:MM", minutes)
# Each mode includes one deliberate overlap so the canvas shows side-by-side blocks.
# The offset OVERLAP_DAY means "the first weekday in the window" (classes only run on
# weekdays, so a fixed offset would make the overlap vanish for weekend sign-ups).
OVERLAP_DAY = "overlap"
EXTRAS = {
    "finals_crunch": [
        ("Chemistry study group",          "Study",       [OVERLAP_DAY], "13:30", 90),
        ("Calculus office hours",          "Class",       [OVERLAP_DAY], "14:00", 60),   # overlaps
        ("Focus block: Calculus practice", "Focus Block", [0, 1, 2], "19:00", 90),
        ("Focus block: Chemistry review",  "Focus Block", [0, 1, 3], "17:30", 90),
        ("Focus block: History essay",     "Focus Block", [2, 4],    "16:00", 90),
    ],
    "daily_flow": [
        ("Robotics club",                  "Personal",    [OVERLAP_DAY], "14:30", 60),   # overlaps Spanish
        ("Focus block: homework",          "Focus Block", [0, 1, 2, 3, 4], "19:00", 60),
        ("Weekend catch-up block",         "Focus Block", [5],       "10:00", 90),
    ],
    "balanced": [
        ("Dentist appointment",            "Personal",    [OVERLAP_DAY], "13:30", 60),   # overlaps History
        ("Recovery buffer: gym or walk",   "Recovery",    [0, 2, 4], "17:00", 60),
        ("Dinner with friends",            "Personal",    [5],       "19:00", 120),
        ("Focus block: coursework",        "Focus Block", [0, 1, 3], "19:00", 45),
    ],
}
# Libraries for weekends, when there are no classes.
WEEKEND_BLOCK = ("Library study block", "Study", "10:00", 120)

# Completed focus minutes per day, oldest -> newest: 7 prior-week days, then this week
# (last value is today). Multiples of 25; the prior week is lower so the trend is visible.
FOCUS_MINUTES = {
    "finals_crunch": ([75, 50, 75, 75, 25, 50, 50],  [75, 100, 125, 100, 150, 125, 50]),
    "daily_flow":    ([50, 50, 25, 50, 50, 0, 25],  [50, 50, 75, 50, 50, 25, 25]),
    "balanced":      ([50, 25, 50, 25, 25, 0, 25],  [50, 25, 50, 25, 50, 0, 25]),
}


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

@contextmanager
def _connection(conn):
    """Yield (connection, owned). Owned connections come from the pool and commit on exit."""
    if conn is not None:
        yield conn, False
    else:
        with db.get_pool().connection() as pooled:
            yield pooled, True


def _zone(name):
    try:
        return ZoneInfo(name or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        return timezone.utc


def _at(day, hhmm, tz):
    hh, mm = hhmm.split(":")
    return datetime(day.year, day.month, day.day, int(hh), int(mm), tzinfo=tz)


def _event_utc(dt):
    """events.start_time/end_time are TEXT in 'YYYY-MM-DD HH:MM:SS' UTC."""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _ts_utc(dt):
    """focus_sessions timestamps are TIMESTAMP WITHOUT TIME ZONE holding UTC."""
    return dt.astimezone(timezone.utc).replace(tzinfo=None, microsecond=0)


def _split_minutes(total):
    """Break a day's focus minutes into 50- and 25-minute sessions."""
    sessions = []
    while total >= 50:
        sessions.append(50)
        total -= 50
    if total >= 25:
        sessions.append(25)
    return sessions


def _normalise_mode(study_mode):
    return study_mode if study_mode in STUDY_MODES else DEFAULT_STUDY_MODE


def _build_events(mode, today, tz):
    """Return [(title, category, start_dt, end_dt, course_or_None)] for the next 7 days."""
    events = []
    overlap_offset = next((o for o in range(7) if (today + timedelta(days=o)).weekday() < 5), 0)
    for offset in range(7):
        day = today + timedelta(days=offset)
        if day.weekday() >= 5:
            title, category, start, minutes = WEEKEND_BLOCK
            blocks = [(title, category, start, minutes, None)]
        elif mode == "finals_crunch":
            blocks = [(t, "Class", s, m, c) for t, c, s, m in REVIEW_SESSIONS]
        elif mode == "balanced":
            blocks = [(t, "Class", s, m, c) for t, c, s, m in CLASSES[:4]]
        else:
            blocks = [(t, "Class", s, m, c) for t, c, s, m in CLASSES]
        for title, category, start, minutes, course in blocks:
            begin = _at(day, start, tz)
            events.append((title, category, begin, begin + timedelta(minutes=minutes)))

        for title, category, offsets, start, minutes in EXTRAS[mode]:
            if offset in offsets or (OVERLAP_DAY in offsets and offset == overlap_offset):
                begin = _at(day, start, tz)
                events.append((title, category, begin, begin + timedelta(minutes=minutes)))
    return events


def _build_sessions(mode, today, now, tz):
    """Return [(started_utc, completed_utc, minutes)] for the prior 14 days, ending today."""
    prior, current = FOCUS_MINUTES[mode]
    daily = prior + current            # 14 values, oldest first; last one is today
    out = []
    for index, minutes in enumerate(daily):
        day = today - timedelta(days=13 - index)
        durations = _split_minutes(minutes)
        if not durations:
            continue
        if day == today:
            # Today: pack sessions backwards from "now" so none are in the future.
            # In UTC: right after the clocks jump forward, "5 minutes ago" in wall-clock
            # terms is an hour that never happened, which would land in the future.
            midnight = datetime(day.year, day.month, day.day, tzinfo=tz)
            end = now.astimezone(timezone.utc) - timedelta(minutes=5)
            for length in reversed(durations):
                start = end - timedelta(minutes=length)
                if start < midnight:
                    break
                out.append((start, end, length))
                end = start - timedelta(minutes=10)
        else:
            start = _at(day, "16:00", tz)
            for length in durations:
                end = start + timedelta(minutes=length)
                out.append((start, end, length))
                start = end + timedelta(minutes=10)
    return out


# ---------------------------------------------------------------------------
# public API
# ---------------------------------------------------------------------------

def seed_sample_week(user_id, study_mode, conn=None, now=None):
    """Insert a sample week tagged ``is_sample``. Idempotent: a user who already has a
    sample week (``has_sample_data``) is left alone. Returns a summary dict."""
    db.ensure_onboarding_schema()
    mode = _normalise_mode(study_mode)

    with _connection(conn) as (c, owned):
        with c.transaction():
            # FOR UPDATE serialises concurrent seeds (double-clicks, two tabs).
            user = c.execute(
                "SELECT username, timezone, has_sample_data FROM users WHERE id = %s FOR UPDATE",
                (user_id,),
            ).fetchone()
            if user is None:
                return {"seeded": False, "reason": "no_user"}
            if user["has_sample_data"]:
                return {"seeded": False, "reason": "already_seeded", "study_mode": mode}

            tz = _zone(user["timezone"])
            now_local = (now or datetime.now(tz)).astimezone(tz)
            today = now_local.date()
            username = user["username"]

            # -- tasks (inserted first so focus sessions can point at them) --------
            task_ids = []
            for title, course, offset, due_time, minutes, priority, done in TASKS[mode]:
                due_date = (today + timedelta(days=offset)).isoformat() if offset is not None else None
                completed_at = None
                if done:
                    completed_at = _ts_utc(now_local + timedelta(days=offset or 0, hours=-2))
                row = c.execute(
                    """INSERT INTO planner_tasks
                           (user_id, username, title, subject, due_date, due_time,
                            estimated_minutes, priority, notes, completed, completed_at, is_sample)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, TRUE)
                       RETURNING id""",
                    (user_id, username, title, course, due_date, due_time, minutes, priority,
                     SAMPLE_NOTE, 1 if done else 0, completed_at),
                ).fetchone()
                task_ids.append(row["id"])

            # -- events: classes, study blocks, planned focus blocks ----------------
            events = _build_events(mode, today, tz)
            for title, category, begin, end in events:
                c.execute(
                    """INSERT INTO events
                           (user_id, username, title, description, category,
                            start_time, end_time, is_all_day, is_sample)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, 0, TRUE)""",
                    (user_id, username, title, SAMPLE_NOTE, category,
                     _event_utc(begin), _event_utc(end)),
                )

            # -- completed focus sessions (focus velocity + streak) -----------------
            sessions = _build_sessions(mode, today, now_local, tz)
            for index, (start, end, minutes) in enumerate(sessions):
                c.execute(
                    """INSERT INTO focus_sessions
                           (user_id, task_id, started_at, completed_at, duration_minutes,
                            planned_minutes, status, mode, note, is_sample)
                       VALUES (%s, %s, %s, %s, %s, %s, 'completed', 'pomodoro', %s, TRUE)""",
                    (user_id, task_ids[index % len(task_ids)], _ts_utc(start), _ts_utc(end),
                     minutes, minutes, "Sample session"),
                )

            c.execute("UPDATE users SET has_sample_data = TRUE WHERE id = %s", (user_id,))
            summary = {"seeded": True, "study_mode": mode, "tasks": len(task_ids),
                       "events": len(events), "focus_sessions": len(sessions)}
        if not owned:
            c.commit()
    return summary


def clear_sample_data(user_id, conn=None):
    """Delete this user's sample rows and nothing else; reset ``has_sample_data``."""
    db.ensure_onboarding_schema()
    with _connection(conn) as (c, owned):
        with c.transaction():
            user = c.execute("SELECT id FROM users WHERE id = %s FOR UPDATE", (user_id,)).fetchone()
            if user is None:
                return {"cleared": False, "reason": "no_user"}

            # A real subtask hanging under a sample task would be removed by the
            # parent_id ON DELETE CASCADE. Promote it to a top-level task first.
            rescued = c.execute(
                """UPDATE planner_tasks SET parent_id = NULL
                    WHERE user_id = %s AND NOT is_sample
                      AND parent_id IN (SELECT id FROM planner_tasks
                                         WHERE user_id = %s AND is_sample)""",
                (user_id, user_id),
            ).rowcount

            # Real focus sessions / events that merely reference a sample task keep
            # living: those foreign keys are ON DELETE SET NULL.
            sessions = c.execute(
                "DELETE FROM focus_sessions WHERE user_id = %s AND is_sample", (user_id,)
            ).rowcount
            events = c.execute(
                "DELETE FROM events WHERE user_id = %s AND is_sample", (user_id,)
            ).rowcount
            tasks = c.execute(
                "DELETE FROM planner_tasks WHERE user_id = %s AND is_sample", (user_id,)
            ).rowcount
            c.execute("UPDATE users SET has_sample_data = FALSE WHERE id = %s", (user_id,))
        if not owned:
            c.commit()
    return {"cleared": True, "tasks": tasks, "events": events, "focus_sessions": sessions,
            "rescued_subtasks": rescued}


def has_sample_data(conn, user_id):
    """True only while sample rows actually exist. If the student already deleted them by
    hand, the stale flag is reset so the dashboard never offers to clear nothing."""
    db.ensure_onboarding_schema()
    row = conn.execute("SELECT has_sample_data FROM users WHERE id = %s", (user_id,)).fetchone()
    if not row or not row["has_sample_data"]:
        return False
    remaining = conn.execute(
        """SELECT EXISTS (SELECT 1 FROM planner_tasks  WHERE user_id = %s AND is_sample)
               OR EXISTS (SELECT 1 FROM events         WHERE user_id = %s AND is_sample)
               OR EXISTS (SELECT 1 FROM focus_sessions WHERE user_id = %s AND is_sample) AS any_left""",
        (user_id, user_id, user_id),
    ).fetchone()["any_left"]
    if not remaining:
        conn.execute("UPDATE users SET has_sample_data = FALSE WHERE id = %s", (user_id,))
        conn.commit()
        return False
    return True



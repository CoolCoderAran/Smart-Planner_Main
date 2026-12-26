"""Sample week and sample semester (Cycle 4).

Gives a brand-new student a realistic, non-empty week so the Adaptive Schedule canvas,
72-hour deadline pressure and focus velocity panels look alive on day one, then lets them
wipe it in one click. With ``semester=True`` there is also something to see in the Planner,
Focus Mode, Rescue my week and Analytics:

* four weeks of finished work with its focus sessions: the pace in each course, the best hours;
* projects and exams whose steps wait for each other, more of them due in the next seven days
  than fits into those days;
* three exams in spaced repetition: one fading, one due soon, one fresh;
* three active Lisp rules, and study blocks for the next two days that follow them.

Every seeded row carries ``is_sample = TRUE`` (planner_tasks, events, focus_sessions,
symbolic_rules) or belongs to a task that does, and ``users.has_sample_data`` records that
sample data exists. Clearing deletes ONLY rows with that marker, so anything the student
created themselves is never touched.

    seed_sample_week(user_id, study_mode, conn=None, now=None, semester=False) -> dict
    clear_sample_data(user_id, conn=None) -> dict
    has_sample_data(conn, user_id) -> bool          (self-healing flag check)

Both mutating functions are atomic: they either finish or change nothing. Pass ``conn``
to run inside a request's connection (the function commits on success); omit it and a
pooled connection is used.
"""
from __future__ import annotations

import re
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import db
import fsrs_scheduler
import pace
import planner
import rebalance
import rules_api
import scheduling_data
from timezones import utc_text, zone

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
# The semester around that week
# ---------------------------------------------------------------------------

# The routine of the last four weeks, by weekday (0 = Monday). The number at the end of a title goes up by one a week.
# (start, course, title, estimated minutes, minutes it took, minutes of pauses, due time, for how many weeks now)
FINISHED = {
    0: [("16:00", CALC, "Calculus problem set 6.1",       60, 84, 4, "21:00", 4),
        ("19:30", SPAN, "Spanish vocabulary, unit 3",     30, 26, 5, "23:59", 4)],
    1: [("07:10", CALC, "Calculus warm-up quiz 1",        35, 47, 0, "21:00", 4),
        ("16:10", CHEM, "Chemistry lab notebook, week 1", 75, 88, 4, "15:00", 4)],      # handed in late
    2: [("16:00", HIST, "US History notes, chapter 11",   60, 58, 2, "21:00", 4),
        ("19:15", ENGL, "English essay paragraph 1",      75, 58, 8, "23:59", 1)],
    3: [("07:05", ENGL, "English reading log, chapter 4", 50, 40, 0, "20:00", 4),
        ("19:20", CHEM, "Chemistry problem set 5.1",      75, 92, 9, "23:59", 4)],
    4: [("07:20", HIST, "US History discussion post 1",   40, 38, 0, "15:00", 1),
        ("15:45", CALC, "Calculus error log, quiz 1",     30, 42, 2, "21:00", 4)],
    5: [("10:00", SPAN, "Spanish listening practice 1",   30, 27, 0, "18:00", 4),
        ("11:00", CHEM, "Chemistry reading, section 5.1", 60, 70, 3, "20:00", 1)],
    6: [("16:00", HIST, "US History primary source 1",    75, 74, 0, "21:00", 4)],
}
# Late evenings that led nowhere, by weekday: (start, minutes until giving up)
GIVEN_UP = {1: ("21:45", 12), 3: ("22:10", 8)}
# The finals have been prepared for 12 days now: 50 minutes from 6 PM, yesterday for the first of these tasks, the day
# before for the second, ...
STUDIED = ("Study for Calculus BC final", "US History essay: final draft", "Chemistry final: study guide")

# Open work: (key, title, course, due in days, due time, estimated minutes, priority, keys of what has to be done first).
# Together with the sample week more than fits before days 5 and 6: that is what Rescue my week has to solve.
PROJECTS = [
    ("sources",  "Research paper: find five sources",        ENGL,  1, "21:00",  90, 1, []),
    ("notes",    "Research paper: annotated bibliography",   ENGL,  2, "21:00", 120, 1, ["sources"]),
    ("outline",  "Research paper: thesis and outline",       ENGL,  3, "21:00",  90, 1, ["notes"]),
    ("draft",    "Research paper: first draft",              ENGL,  5, "23:59", 270, 1, ["outline"]),
    ("cited",    "Research paper: works cited page",         ENGL,  5, "23:59",  30, 1, ["notes"]),
    ("final",    "Research paper: final version",            ENGL,  6, "23:59", 120, 1, ["draft", "cited"]),
    ("data",     "Titration lab: analyze the data",          CHEM,  2, "18:00",  75, 1, []),
    ("report",   "Titration lab: write the report",          CHEM,  4, "23:59", 180, 1, ["data"]),
    ("series",   "Series and sequences: summary sheet",      CALC,  3, "20:00",  60, 2, []),
    ("problems", "Series and sequences: practice problems",  CALC,  5, "20:00", 150, 2, ["series"]),
    ("calc",     "AP Calculus mock exam",                    CALC,  8, "09:00",  90, 2, ["problems"]),
    ("chem",     "AP Chemistry mock exam",                   CHEM, 10, "09:00",  90, 2, ["report"]),
    ("oral",     "Spanish oral exam",                        SPAN, 13, "14:00",  45, 2, []),
]
# Exams in spaced repetition and their reviews so far: (days ago, rating)
REVIEWED = {
    "calc": [(19, "good"), (12, "again"), (11, "hard"), (9, "good")],       # fading: a review is due
    "chem": [(12, "hard"), (10, "good"), (5, "hard")],                      # due in about three days
    "oral": [(8, "good"), (3, "good")],                                     # fresh for two more weeks
}
RULES = [
    ("No Calculus after 8 PM", 10, """(defrule no-late-calculus :hard "No Calculus after 8 PM." (task slot)
  (not (and (string-equal (task-course task) "Calculus BC") (> (slot-end-hour slot) 20.0))))"""),
    ("Keep Friday evenings free", 5, """(defrule friday-evenings-off :hard "Keep Friday evenings free." (slot)
  (not (and (eq (slot-day-of-week slot) :fri) (> (slot-end-hour slot) 18.0))))"""),
    ("Do the most important work when I focus best", 0,
     """(defrule p1-in-my-best-hours :soft "The most important work goes where I focus best." (task slot user-profile)
  (if (eq (task-priority task) :p1) (* 100 (- (user-energy-at-hour slot user-profile) 0.75)) 0))"""),
]
PLANNED_DAYS = 2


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


def _at(day, hhmm, tz):
    hh, mm = hhmm.split(":")
    return datetime(day.year, day.month, day.day, int(hh), int(mm), tzinfo=tz)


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


def _add_task(c, user_id, **columns):
    return planner.insert_task(c, user_id, notes=SAMPLE_NOTE, is_sample=True, **columns)


def _add_history(c, user_id, today, tz, studied):
    """Four weeks of finished work. Returns its focus sessions: (task id, start, end, minutes of focus).
    ``studied``: the ids of the open tasks somebody has worked on in turns for 12 days."""
    sessions = []
    for days_ago in range(1, 13) if studied else ():
        begin = _at(today - timedelta(days=days_ago), "18:00", tz)
        sessions.append((studied[(days_ago - 1) % len(studied)], begin, begin + timedelta(minutes=50), 50))
    for days_ago in range(28, 0, -1):
        day, week = today - timedelta(days=days_ago), (days_ago - 1) // 7      # week 0: the seven days up to yesterday
        for start, course, title, estimate, took, paused, due, weeks in FINISHED[day.weekday()]:
            if week >= weeks:
                continue
            took += 2 * week                                                   # practice helps
            begin, mine = _at(day, start, tz), []
            for minutes in ([took] if took <= 60 else [50, took - 50]):
                end = begin + timedelta(minutes=minutes + (0 if mine else paused))
                mine.append((begin, end, minutes))
                begin = end + timedelta(minutes=10)
            task_id = _add_task(
                c, user_id, title=re.sub(r"\d+$", lambda n: str(int(n[0]) + weeks - 1 - week), title), subject=course,
                due_date=day.isoformat(), due_time=due, estimated_minutes=estimate, priority=2, completed=1,
                completed_at=utc_text(mine[-1][1]))
            sessions += [(task_id, *session) for session in mine]
        if day.weekday() in GIVEN_UP:
            start, minutes = GIVEN_UP[day.weekday()]
            begin = _at(day, start, tz)
            sessions.append((None, begin, begin + timedelta(minutes=minutes), None))
    return sessions


def _add_projects(c, user_id, mode, today, now):
    """Open work with its prerequisites, the exams in spaced repetition and the rules."""
    ids = {}
    if mode == "finals_crunch":                 # those first days are full without them
        today += timedelta(days=4)
    for key, title, course, days, due, minutes, priority, _needs in PROJECTS:
        ids[key] = _add_task(c, user_id, title=title, subject=course, due_time=due, estimated_minutes=minutes,
                             due_date=(today + timedelta(days=days)).isoformat(), priority=priority)
    planner.add_prerequisites(c, user_id, [(ids[key], ids[need]) for key, *_rest, needs in PROJECTS for need in needs])
    for key, reviews in REVIEWED.items():
        for days, rating in reviews:
            fsrs_scheduler.record_review(c, user_id, ids[key], rating, now=now - timedelta(days=days))
    for text, priority, code in RULES:
        rule = rules_api.validate_program(code)
        c.execute("""INSERT INTO symbolic_rules (user_id, name, kind, source_nl, lisp_code, priority, is_sample)
                     VALUES (%s, %s, %s, %s, %s, %s, TRUE) ON CONFLICT (user_id, name) DO NOTHING""",
                  (user_id, rule.name, rule.kind, text, code, priority))


def _add_plan(c, user_id, now):
    """Study blocks for the next days, from the real scheduler: they fit the calendar, the prerequisites and the rules. Nothing on it
    comes too late: what has no time left before its deadline is what Rescue my week is there for."""
    tasks, events, _blocks, cfg, meta = scheduling_data.load_inputs(c, user_id, now=now)
    rules, _warnings = rules_api.active_rules(c, user_id)
    cfg = replace(cfg, profiles=("recommended",), iterations=20, time_budget_ms=2000)
    until = utc_text(now + timedelta(days=PLANNED_DAYS))
    result, _cfg = pace.plan(tasks, events, cfg, rules=rules, usual=meta["sustainable_daily_minutes"])
    rebalance.add_blocks(c, user_id, [b for b in result.options[0]["blocks"] if b["start_utc"] < until and b["task_id"] > 0 and not b["late"]])


# ---------------------------------------------------------------------------
# public API
# ---------------------------------------------------------------------------

def seed_sample_week(user_id, study_mode, conn=None, now=None, semester=False):
    """Insert a sample week tagged ``is_sample``, or a whole ``semester``. Idempotent: a user who already
    has sample data (``has_sample_data``) is left alone. Returns a summary dict."""
    mode = _normalise_mode(study_mode)

    with _connection(conn) as (c, owned):
        with c.transaction():
            # FOR UPDATE serialises concurrent seeds (double-clicks, two tabs).
            user = c.execute(
                "SELECT timezone, has_sample_data FROM users WHERE id = %s FOR UPDATE",
                (user_id,),
            ).fetchone()
            if user is None:
                return {"seeded": False, "reason": "no_user"}
            if user["has_sample_data"]:
                return {"seeded": False, "reason": "already_seeded", "study_mode": mode}

            tz = zone(user["timezone"], timezone.utc)
            now_local = (now or datetime.now(tz)).astimezone(tz)
            today = now_local.date()

            # -- tasks (inserted first so focus sessions can point at them) --------
            task_ids, studied = [], []
            for title, course, offset, due_time, minutes, priority, done in TASKS[mode]:
                if done and semester:
                    continue                                # its history has finished tasks with their focus time
                due_date = (today + timedelta(days=offset)).isoformat() if offset is not None else None
                completed_at = None
                if done:
                    completed_at = utc_text(now_local + timedelta(days=offset or 0, hours=-2))
                task_ids.append(_add_task(
                    c, user_id, title=title, subject=course, due_date=due_date, due_time=due_time,
                    estimated_minutes=minutes, priority=priority, completed=int(done), completed_at=completed_at))
                if title in STUDIED:
                    studied.append(task_ids[-1])

            # -- events: classes, study blocks, planned focus blocks ----------------
            events = [event for days in ((-7, 0, 7) if semester else (0,))
                      for event in _build_events(mode, today + timedelta(days=days), tz)]
            c.cursor().executemany(
                """INSERT INTO events
                       (user_id, title, description, category,
                        start_time, end_time, is_all_day, is_sample)
                   VALUES (%s, %s, %s, %s, %s, %s, 0, TRUE)""",
                [(user_id, title, SAMPLE_NOTE, category, utc_text(begin), utc_text(end))
                 for title, category, begin, end in events])

            # -- focus sessions (focus velocity + streak): (task, start, end, minutes or None if given up) --
            if semester:
                sessions = _add_history(c, user_id, today, tz, studied)
            else:
                sessions = [(task_ids[index % len(task_ids)], *session)
                            for index, session in enumerate(_build_sessions(mode, today, now_local, tz))]
            latest = max((s for s in sessions if s[3]), key=lambda s: s[1])
            c.cursor().executemany(
                """INSERT INTO focus_sessions
                       (user_id, task_id, started_at, completed_at, duration_minutes, planned_minutes,
                        total_paused_seconds, pause_count, status, outcome, mode, note, is_sample)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'pomodoro', %s, TRUE)""",
                [(user_id, task_id, utc_text(start), utc_text(end), minutes or 0, minutes or 25,
                  *(((end - start) // timedelta(seconds=1) - 60 * minutes, int(end - start > timedelta(minutes=minutes)),
                     "completed", None) if minutes else (0, 0, "abandoned", "abandoned")),
                  "Number 4 is the hard one: ask about it in class." if (task_id, start, end, minutes) == latest else None)
                 for task_id, start, end, minutes in sessions])

            if semester:
                _add_projects(c, user_id, mode, today, now_local)
                _add_plan(c, user_id, now_local)

            c.execute("UPDATE users SET has_sample_data = TRUE WHERE id = %s", (user_id,))
            summary = {"seeded": True, "study_mode": mode, **c.execute(
                """SELECT (SELECT COUNT(*) FROM planner_tasks  WHERE user_id = %(user)s AND is_sample) AS tasks,
                          (SELECT COUNT(*) FROM events         WHERE user_id = %(user)s AND is_sample) AS events,
                          (SELECT COUNT(*) FROM focus_sessions WHERE user_id = %(user)s AND is_sample) AS focus_sessions,
                          (SELECT COUNT(*) FROM symbolic_rules WHERE user_id = %(user)s AND is_sample) AS rules""",
                {"user": user_id}).fetchone()}
        if not owned:
            c.commit()
    return summary


def clear_sample_data(user_id, conn=None):
    """Delete this user's sample rows and nothing else; reset ``has_sample_data``. The energy picked for today was about the sample
    tasks, so the student is asked again."""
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
            tasks = c.execute(                      # takes its prerequisites and reviews along
                "DELETE FROM planner_tasks WHERE user_id = %s AND is_sample", (user_id,)
            ).rowcount
            rules = c.execute(
                "DELETE FROM symbolic_rules WHERE user_id = %s AND is_sample", (user_id,)
            ).rowcount
            c.execute("DELETE FROM daily_energy WHERE user_id = %s", (user_id,))
            c.execute("UPDATE users SET has_sample_data = FALSE WHERE id = %s", (user_id,))
        if not owned:
            c.commit()
    return {"cleared": True, "tasks": tasks, "events": events, "focus_sessions": sessions, "rules": rules,
            "rescued_subtasks": rescued}


def has_sample_data(conn, user_id):
    """True only while sample rows actually exist. If the student already deleted them by
    hand, the stale flag is reset so the dashboard never offers to clear nothing."""
    row = conn.execute("SELECT has_sample_data FROM users WHERE id = %s", (user_id,)).fetchone()
    if not row or not row["has_sample_data"]:
        return False
    remaining = conn.execute(
        """SELECT EXISTS (SELECT 1 FROM planner_tasks  WHERE user_id = %s AND is_sample)
               OR EXISTS (SELECT 1 FROM events         WHERE user_id = %s AND is_sample)
               OR EXISTS (SELECT 1 FROM focus_sessions WHERE user_id = %s AND is_sample)
               OR EXISTS (SELECT 1 FROM symbolic_rules WHERE user_id = %s AND is_sample) AS any_left""",
        (user_id, user_id, user_id, user_id),
    ).fetchone()["any_left"]
    if not remaining:
        conn.execute("UPDATE users SET has_sample_data = FALSE WHERE id = %s", (user_id,))
        conn.commit()
        return False
    return True



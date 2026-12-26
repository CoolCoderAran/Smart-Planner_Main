"""Pure sample data (no database): Lisp rules, scheduler configs, crunch weeks, focus logs.

The same rule sources used to be pasted into three files; the scheduler ``cfg()`` helper into
four. Unit and property tests import these directly (Hypothesis can't use function-scoped
fixtures); tests/conftest.py also exposes them as fixtures.
"""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

NEW_YORK = ZoneInfo("America/New_York")

RULES = {
    "no_late_math": """(defrule no-late-math :hard "No math after 7 PM." (task slot)
  (not (and (string-equal (task-course task) "Math") (>= (slot-hour slot) 19.0))))""",
    "no_morning_math": """(defrule no-morning-math :hard "No math before noon." (task slot)
  (not (and (string-equal (task-course task) "Math") (< (slot-hour slot) 12.0))))""",
    "afternoon_history": """(defrule afternoon-history :soft (task slot)
  (if (and (string-equal (task-course task) "History") (>= (slot-hour slot) 15.0)) 40 0))""",
    "fewer_switches": "(defrule fewer-switches :soft (task prev-task) (if (context-switch? prev-task task) -40 0))",
    "daily_budget": """(defrule budget :soft (task slot state)
  (if (> (+ (slot-load-today state slot) (slot-minutes slot)) 180) -100 0))""",
    "morning_stem": """(defrule morning-stem :soft (task slot prefs)
  (cond ((and (eq (task-priority task) :p1) (is-peak-window? slot prefs)) 25)
        (t 0)))""",
    "exam_recovery": """(defrule exam-recovery :hard (slot state)
  (every (lambda (e) (or (not (search "exam" (string-downcase (event-title e))))
                         (< (minutes-since-event-end e slot) 0)
                         (>= (minutes-since-event-end e slot) 30)))
         (day-events state slot)))""",
    "never_math": '(defrule never-math :hard (task) (not (string-equal (task-course task) "Math")))',
    "anything_goes": "(defrule anything-goes :hard (task) t)",
    "no_weekend_stats": """(defrule no-weekend-stats :hard (task slot)
  (not (and (string-equal (task-course task) "Stats")
            (member (slot-day-of-week slot) '(:sat :sun)))))""",
    "no_early_anything": "(defrule no-early-anything :hard (slot) (>= (slot-hour slot) 10.0))",
}


def binding(src, priority=0, rid=1):
    """Compile ``src`` and wrap it the way the scheduler receives active rules."""
    from lisp_engine import RuleBinding, validate_program
    rule = validate_program(src)
    return RuleBinding(rid, rule.name, rule.kind, priority, rule)


def scheduler_config(now, tz=NEW_YORK, **kw):
    """A SchedulerConfig with small, deterministic search budgets."""
    import mcts_scheduler as m
    base = dict(tz=tz, now=now, horizon_days=3, work_start=9 * 60, work_end=22 * 60,
                iterations=250, time_budget_ms=5000, seed=7)
    base.update(kw)
    return m.SchedulerConfig(**base)


def crunch_week(now):
    """An over-full week: a 300-minute prerequisite with two tight dependents, a lecture-heavy
    Monday and a lab Tuesday (the Rescue my week scenario)."""
    import mcts_scheduler as m
    tasks = [m.TaskSpec(1, "Data cleaning", 300, deadline=now + timedelta(days=2), priority=1, course="Stats"),
             m.TaskSpec(2, "Results section", 240, deadline=now + timedelta(days=3), priority=1, depends_on=(1,)),
             m.TaskSpec(3, "Discussion", 200, deadline=now + timedelta(days=4), priority=2, depends_on=(1,)),
             m.TaskSpec(4, "Reading", 120, deadline=now + timedelta(days=6), priority=3, course="History"),
             m.TaskSpec(5, "Optional extra credit", 180, priority=3)]
    events = [m.CalendarEvent(id=11, title="Lecture", start=now.replace(hour=9), end=now.replace(hour=15)),
              m.CalendarEvent(id=12, title="Lab", start=(now + timedelta(days=1)).replace(hour=13),
                              end=(now + timedelta(days=1)).replace(hour=17))]
    return tasks, events


def focus_log(now, days=10):
    """Telemetry samples: focused mornings, abandoned/paused nights, steady afternoons."""
    import telemetry_engine as te
    sessions = []
    for d in range(days):
        day = (now - timedelta(days=days - d)).date().isoformat()
        when = now - timedelta(days=days - d)
        sessions.append(te.SessionSample(9, day, True, 50, 0, when))
        sessions.append(te.SessionSample(22, day, False, 15, 20, when))
        sessions.append(te.SessionSample(14, day, True, 60 + 10 * (d % 3), 5, when))
    return sessions


MONDAY_8AM = datetime(2027, 1, 4, 8, 0, tzinfo=NEW_YORK)

# A realistic Structured Outputs payload for a syllabus: includes a wrong AI date (t1), a
# prerequisite cycle (t4 <-> t5) and an unknown reference (t9). Anchor: Wed 2026-01-14.
SYLLABUS_EXTRACTION = {
    "course_name": "PSYC 101 — Intro to Psychology",
    "notes": ["Quiz dates may shift; check Canvas."],
    "items": [
        {"ref": "t1", "title": "Problem Set 1", "kind": "assignment", "due_expression": "due Friday",
         "due_date": "2026-01-17", "due_time": None, "estimated_minutes": 120, "priority_hint": "medium",
         "difficulty": 2, "depends_on": [], "subtasks": []},
        {"ref": "t2", "title": "Read Chapters 1-3", "kind": "reading", "due_expression": "next Tuesday",
         "due_date": "2026-01-20", "due_time": None, "estimated_minutes": 180, "priority_hint": "low",
         "difficulty": 1, "depends_on": [], "subtasks": []},
        {"ref": "t3", "title": "Midterm Exam", "kind": "exam", "due_expression": "Week 3", "due_date": None,
         "due_time": "10:00", "estimated_minutes": 360, "priority_hint": "high", "difficulty": 3, "depends_on": ["t1", "t2"],
         "subtasks": [{"title": "Make flashcards", "estimated_minutes": 60, "due_expression": "Week 3 Monday", "due_date": None},
                      {"title": "Practice exam", "estimated_minutes": 90, "due_expression": None, "due_date": None}]},
        {"ref": "t4", "title": "Research Paper Proposal", "kind": "project", "due_expression": "end of month",
         "due_date": "2026-01-31", "due_time": None, "estimated_minutes": 150, "priority_hint": "medium",
         "difficulty": 2, "depends_on": ["t5"], "subtasks": []},
        {"ref": "t5", "title": "Final Paper", "kind": "project", "due_expression": "Mar 5 at 11:59pm",
         "due_date": "2026-03-05", "due_time": None, "estimated_minutes": 900, "priority_hint": "high",
         "difficulty": 3, "depends_on": ["t4", "t9"],
         "subtasks": [{"title": "Outline", "estimated_minutes": 90, "due_expression": "Feb 13", "due_date": "2026-02-13"},
                      {"title": "Draft", "estimated_minutes": 300, "due_expression": "Feb 27", "due_date": "2026-02-27"}]},
    ],
}

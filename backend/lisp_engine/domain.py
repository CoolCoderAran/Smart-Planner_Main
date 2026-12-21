"""Read-only Syllabix scheduling primitives.

Host objects are plain ``__slots__`` classes built by the scheduler bridge
(``symbolic_policy.py``). Lisp code can only reach them through the accessors below, which
type-check their arguments, so a rule can neither mutate scheduler state nor reach Python
attributes. Times are "abs minutes" (minutes from local midnight of day 0, as in
``mcts_scheduler``); hours are local wall-clock floats (``9.5`` = 9:30 AM).

Static type tags (``argtypes``) let the compiler reject ``(slot-hour task)`` before a rule is
ever saved. ``task?`` means "a task or nil" (the ``prev-task`` parameter).
"""
from .errors import LispRuntimeError
from .reader import intern, to_str
from .runtime import builtin, lisp_bool, mk_list

DAY = 1440
WEEKDAYS = tuple(intern(k) for k in (":mon", ":tue", ":wed", ":thu", ":fri", ":sat", ":sun"))
PRIORITIES = {1: intern(":p1"), 2: intern(":p2"), 3: intern(":p3")}
P4 = intern(":p4")


class Task:
    __slots__ = ("id", "title", "course", "priority", "difficulty", "duration", "deadline", "deps", "estimate")

    def __init__(self, id, title="", course="", priority=2, difficulty=2, duration=0, deadline=None, deps=(),
                 estimate=None):
        self.id = id
        self.title = title
        self.course = course or "General"
        self.priority = priority
        self.difficulty = difficulty
        self.duration = duration          # calibrated remaining minutes (focus velocity applied)
        self.deadline = deadline          # abs minutes or None
        self.deps = tuple(deps)
        self.estimate = estimate          # the student's own estimate (before calibration)

    def lisp_repr(self):
        return f"#<task {self.id} {to_str(self.title)}>"


class Slot:
    __slots__ = ("start", "end", "day", "weekday", "load_today", "date")

    def __init__(self, start, end, weekday, load_today=0, date=""):
        self.start = start
        self.end = end
        self.day = start // DAY
        self.weekday = weekday            # 0 = Monday
        self.load_today = load_today      # minutes of *other* study blocks that day
        self.date = date

    def lisp_repr(self):
        return f"#<slot {self.date} {(self.start % DAY) / 60:.2f}h-{(self.end - self.day * DAY) / 60:.2f}h>"


class Event:
    __slots__ = ("title", "start", "end", "all_day", "busy", "visible")

    def __init__(self, title, start, end, all_day=False, busy=True, visible=True):
        self.title = title or ""
        self.start = start
        self.end = end
        self.all_day = all_day
        self.busy = busy
        self.visible = visible

    def lisp_repr(self):
        return f"#<event {to_str(self.title)}>"


class State:
    """Read-only view of the schedule around a candidate slot."""
    __slots__ = ("events_by_day",)

    def __init__(self, events_by_day):
        self.events_by_day = events_by_day   # day index -> tuple(Event)

    def lisp_repr(self):
        return "#<schedule-state>"


class Prefs:
    __slots__ = ("work_start", "work_end", "peak_start", "peak_end", "max_daily", "block_minutes")

    def __init__(self, work_start=540, work_end=1260, peak_start=540, peak_end=720, max_daily=240,
                 block_minutes=50):
        self.work_start, self.work_end = work_start, work_end
        self.peak_start, self.peak_end = peak_start, peak_end
        self.max_daily, self.block_minutes = max_daily, block_minutes

    def lisp_repr(self):
        return "#<prefs>"


class Now:
    __slots__ = ("abs",)

    def __init__(self, abs_minutes):
        self.abs = abs_minutes

    def lisp_repr(self):
        return "#<now>"


class UserProfile:
    """The student's learned velocity + energy (Cognitive Engine v3, telemetry_engine.py), as plain
    numbers: log-multipliers per scope and a 24-hour efficiency curve in [0, 1]."""
    __slots__ = ("global_log", "course_log", "size_log", "energy")

    def __init__(self, global_log=0.0, course_log=None, size_log=None, energy=None):
        self.global_log = float(global_log)
        self.course_log = dict(course_log or {})
        self.size_log = dict(size_log or {})
        self.energy = tuple(energy) if energy else (0.75,) * 24

    def multiplier(self, course, estimate):
        import math
        key = " ".join(str(course or "").lower().split()) or "general"
        size = "short" if estimate <= 30 else "medium" if estimate <= 60 else "deep"
        mu = self.global_log + (self.course_log.get(key, self.global_log) - self.global_log) \
            + (self.size_log.get(size, self.global_log) - self.global_log)
        return min(2.5, max(0.5, math.exp(mu)))

    def lisp_repr(self):
        return "#<user-profile>"


def _want(obj, cls, who, what):
    if type(obj) is not cls:
        raise LispRuntimeError(f"{who}: expected a {what}, got {to_str(obj)}")
    return obj


# ---------------------------------------------------------------------------
# Tasks
# ---------------------------------------------------------------------------

@builtin("task-priority", 1, argtypes=("task",))
def _task_priority(t):
    """:p1 (highest) .. :p4."""
    return PRIORITIES.get(_want(t, Task, "task-priority", "task").priority, P4)


@builtin("task-priority-level", 1, argtypes=("task",))
def _task_priority_level(t):
    """Numeric priority, 1 (highest) .. 4."""
    p = _want(t, Task, "task-priority-level", "task").priority
    return p if p in (1, 2, 3) else 4


@builtin("task-duration", 1, argtypes=("task",))
def _task_duration(t):
    """Remaining minutes, already calibrated by the student's focus velocity."""
    return _want(t, Task, "task-duration", "task").duration


@builtin("task-due-in-hours", 2, argtypes=("task", "now"))
def _task_due_in_hours(t, now):
    t = _want(t, Task, "task-due-in-hours", "task")
    now = _want(now, Now, "task-due-in-hours", "now")
    return None if t.deadline is None else (t.deadline - now.abs) / 60.0


@builtin("task-depends-on", 1, argtypes=("task",))
def _task_depends_on(t):
    return mk_list(_want(t, Task, "task-depends-on", "task").deps)


@builtin("task-course", 1, argtypes=("task",))
def _task_course(t):
    return _want(t, Task, "task-course", "task").course


@builtin("task-title", 1, argtypes=("task",))
def _task_title(t):
    return _want(t, Task, "task-title", "task").title


@builtin("task-id", 1, argtypes=("task",))
def _task_id(t):
    return _want(t, Task, "task-id", "task").id


@builtin("task-difficulty", 1, argtypes=("task",))
def _task_difficulty(t):
    return _want(t, Task, "task-difficulty", "task").difficulty


@builtin("context-switch?", 2, trace=True, argtypes=("task?", "task?"))
def _context_switch(prev, nxt):
    """T when two consecutive blocks belong to different courses (nil if either is nil)."""
    if prev is None or nxt is None:
        return None
    a = _want(prev, Task, "context-switch?", "task")
    b = _want(nxt, Task, "context-switch?", "task")
    return lisp_bool(a.course.strip().lower() != b.course.strip().lower())


# ---------------------------------------------------------------------------
# Slots
# ---------------------------------------------------------------------------

@builtin("slot-hour", 1, argtypes=("slot",))
def _slot_hour(s):
    s = _want(s, Slot, "slot-hour", "slot")
    return (s.start - s.day * DAY) / 60.0


@builtin("slot-end-hour", 1, argtypes=("slot",))
def _slot_end_hour(s):
    s = _want(s, Slot, "slot-end-hour", "slot")
    return (s.end - s.day * DAY) / 60.0


@builtin("slot-minutes", 1, argtypes=("slot",))
def _slot_minutes(s):
    s = _want(s, Slot, "slot-minutes", "slot")
    return s.end - s.start


@builtin("slot-day-of-week", 1, argtypes=("slot",))
def _slot_dow(s):
    """:mon .. :sun"""
    return WEEKDAYS[_want(s, Slot, "slot-day-of-week", "slot").weekday]


@builtin("slot-days-from-today", 1, argtypes=("slot",))
def _slot_days(s):
    return _want(s, Slot, "slot-days-from-today", "slot").day


@builtin("slot-date", 1, argtypes=("slot",))
def _slot_date(s):
    return _want(s, Slot, "slot-date", "slot").date


@builtin("slot-load-today", 2, argtypes=("state", "slot"))
def _slot_load_today(state, s):
    """Minutes of other study blocks already scheduled on the slot's day."""
    _want(state, State, "slot-load-today", "schedule state")
    return _want(s, Slot, "slot-load-today", "slot").load_today


@builtin("is-peak-window?", 2, trace=True, argtypes=("slot", "prefs"))
def _is_peak(s, prefs):
    s = _want(s, Slot, "is-peak-window?", "slot")
    p = _want(prefs, Prefs, "is-peak-window?", "prefs")
    minute = s.start - s.day * DAY
    return lisp_bool(p.peak_start <= minute < p.peak_end)


# ---------------------------------------------------------------------------
# Calendar events
# ---------------------------------------------------------------------------

@builtin("day-events", 2, argtypes=("state", "slot"))
def _day_events(state, s):
    """Calendar events on the slot's day (hidden and free/transparent ones included: filter
    with calendar-visible? and all-day-busy?). Movable Syllabix study blocks are excluded."""
    state = _want(state, State, "day-events", "schedule state")
    s = _want(s, Slot, "day-events", "slot")
    return mk_list(state.events_by_day.get(s.day, ()))


@builtin("event-title", 1, argtypes=("event",))
def _event_title(e):
    return _want(e, Event, "event-title", "event").title


@builtin("event-start-hour", 1, argtypes=("event",))
def _event_start_hour(e):
    e = _want(e, Event, "event-start-hour", "event")
    return (e.start % DAY) / 60.0


@builtin("event-end-hour", 1, argtypes=("event",))
def _event_end_hour(e):
    e = _want(e, Event, "event-end-hour", "event")
    return (e.end - (e.start // DAY) * DAY) / 60.0


@builtin("minutes-since-event-end", 2, argtypes=("event", "slot"))
def _minutes_since_event_end(e, s):
    """Minutes from the event's end to the slot's start (negative if the slot starts first)."""
    e = _want(e, Event, "minutes-since-event-end", "event")
    s = _want(s, Slot, "minutes-since-event-end", "slot")
    return s.start - e.end


@builtin("all-day-busy?", 1, trace=True, argtypes=("event",))
def _all_day_busy(e):
    e = _want(e, Event, "all-day-busy?", "event")
    return lisp_bool(e.all_day and e.busy)


@builtin("calendar-visible?", 1, trace=True, argtypes=("event",))
def _calendar_visible(e):
    return lisp_bool(_want(e, Event, "calendar-visible?", "event").visible)


@builtin("calibrated-duration", 2, argtypes=("task", "profile"))
def _calibrated_duration(t, p):
    """The task's estimate scaled by the student's learned velocity for its course and size."""
    t = _want(t, Task, "calibrated-duration", "task")
    p = _want(p, UserProfile, "calibrated-duration", "user profile")
    est = t.estimate if t.estimate else t.duration
    return int(round(est * p.multiplier(t.course, est))) if est else 0


@builtin("user-energy-at-hour", 2, argtypes=("slot", "profile"))
def _user_energy_at_hour(s, p):
    """The student's measured focus efficiency (0..1) at the slot's start hour."""
    s = _want(s, Slot, "user-energy-at-hour", "slot")
    p = _want(p, UserProfile, "user-energy-at-hour", "user profile")
    return float(p.energy[((s.start - s.day * DAY) // 60) % 24])


@builtin("user-velocity", 1, argtypes=("profile",))
def _user_velocity(p):
    """Overall actual/estimated ratio (1.2 = tasks take 20% longer than planned)."""
    import math
    return round(math.exp(_want(p, UserProfile, "user-velocity", "user profile").global_log), 3)


# ---------------------------------------------------------------------------
# Preferences
# ---------------------------------------------------------------------------

def _pref(name, attr, hours):
    def impl(p):
        value = getattr(_want(p, Prefs, name, "prefs"), attr)
        return value / 60.0 if hours else value
    impl.__name__ = name
    builtin(name, 1, argtypes=("prefs",))(impl)


_pref("prefs-peak-start", "peak_start", True)
_pref("prefs-peak-end", "peak_end", True)
_pref("prefs-work-start", "work_start", True)
_pref("prefs-work-end", "work_end", True)
_pref("prefs-max-daily-minutes", "max_daily", False)
_pref("prefs-block-minutes", "block_minutes", False)

TYPE_CLASSES = {"task": Task, "slot": Slot, "state": State, "prefs": Prefs, "now": Now, "event": Event,
                "profile": UserProfile}

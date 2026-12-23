"""Random but reproducible scheduling problems, from a plain ``random.Random``: the same seed gives
the same week everywhere. Used to compare two implementations of the scheduler on equal terms (the
old one with a faster one, or Python with the Go sidecar), so it aims for awkward weeks: DST
switches, overloaded days, prerequisites that can't be met, blocks already on the calendar, rules
that contradict each other or break."""
import random
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

ZONES = ["America/New_York", "UTC", "Asia/Kolkata", "Australia/Lord_Howe", "America/St_Johns", "Europe/London"]
STARTS = [(2027, 1, 4), (2027, 3, 12), (2027, 3, 26), (2027, 4, 2), (2027, 10, 1), (2027, 10, 30), (2027, 11, 5), (2028, 2, 27)]
COURSES = ["Math", "math ", "History", "Física", "ΦΥΣΙΚΉ ΣΑΣ", "İstanbul Art", "Straße", "日本語", "", "CS 101"]
TITLES = ["Problem set 4", "Essay \"draft\"", "Read ch. 3 \\ 4", "Exam review", "Lab 🧪 report", "", "x" * 90]

RULES = {      # name: (kind, source)
    "no-late-math": """(defrule no-late-math :hard "No math after 7 PM." (task slot)
        (not (and (string-equal (task-course task) "Math") (>= (slot-hour slot) 19.0))))""",
    "exam-recovery": """(defrule exam-recovery :hard "Rest after exams." (slot state)
        (every (lambda (e) (or (not (search "exam" (string-downcase (event-title e))))
                               (< (minutes-since-event-end e slot) 0) (>= (minutes-since-event-end e slot) 60)))
               (day-events state slot)))""",
    "short-days": "(defrule short-days :hard (task state slot) (<= (+ (slot-load-today state slot) (slot-minutes slot)) (if (<= (task-priority-level task) 1) 240 150)))",
    "no-back-to-back": "(defrule no-back-to-back :hard (task prev-task) (not (and prev-task (= (task-id task) (task-id prev-task)))))",
    "weekends-off": "(defrule weekends-off :hard (slot) (not (member (slot-day-of-week slot) '(:sat :sun))))",
    "afternoon-history": '(defrule afternoon-history :soft (task slot) (if (and (search "hist" (string-downcase (task-course task))) (>= (slot-hour slot) 15)) 40 0))',
    "fewer-switches": "(defrule fewer-switches :soft (task prev-task) (if (context-switch? prev-task task) -40 0))",
    "budget": "(defrule budget :soft (task slot state) (if (> (+ (slot-load-today state slot) (slot-minutes slot)) 180) -100 0))",
    "peak-first": """(defrule peak-first :soft (task slot prefs)
        (cond ((and (eq (task-priority task) :p1) (is-peak-window? slot prefs)) 25) ((< (slot-hour slot) (prefs-peak-start prefs)) -5/2) (t 0)))""",
    "energy": "(defrule energy :soft (slot user-profile) (* 30 (- (user-energy-at-hour slot user-profile) 0.5)))",
    "slow-courses-early": """(defrule slow-courses-early :soft (task slot user-profile)
        (- (/ (- (calibrated-duration task user-profile) (task-duration task)) (+ 1 (slot-days-from-today slot)))))""",
    "due-soon": "(defrule due-soon :soft (task now slot) (let ((h (task-due-in-hours task now))) (if (and h (< h 48)) (- 20 (* 2 (slot-days-from-today slot))) 1/3)))",
    "lunch": "(defrule lunch :soft (slot) (when (and (< (slot-hour slot) 13) (> (slot-end-hour slot) 12)) -15.5))",
    # accepted when saved, but break for some task or slot in the middle of a search
    "breaks-hard": '(defrule breaks-hard :hard (task) (if (string-equal (task-title task) "Exam review") (car 5) t))',
    "breaks-soft": "(defrule breaks-soft :soft (task slot) (if (and (= (task-id task) 3) (> (slot-hour slot) 17)) (/ 1 0) 5))",
}


def rule_bindings(rng, names=None):
    """Active rules as the scheduler receives them; compiled without the smoke run, so the broken ones get in."""
    from lisp_engine import RuleBinding, compile_program
    names = names if names is not None else rng.sample(sorted(RULES), rng.choice([0, 0, 1, 2, 3, 5, 8]))
    out = []
    for i, name in enumerate(names, 1):
        rule = compile_program(RULES[name])
        out.append(RuleBinding(100 + i, rule.name, rule.kind, rng.choice([0, 0, 10, 50, 100]), rule))
    return out


def random_week(seed, *, iterations=None, profiles=None, max_tasks=25, rules=None):
    """``(tasks, events, cfg, existing, rules)`` for :func:`mcts_scheduler.optimize`."""
    import mcts_scheduler as m
    from lisp_engine import UserProfile
    rng = random.Random(f"week {seed}")
    tz = ZoneInfo(rng.choice(ZONES))
    now = datetime(*rng.choice(STARTS), rng.randrange(24), rng.randrange(60), tzinfo=tz)
    horizon = rng.choice([1, 3, 7, 14, 14, 21])
    work_start = rng.choice([0, 6 * 60, 8 * 60 + 30, 9 * 60, 14 * 60])
    block = rng.choice([25, 50, 50, 90])
    slot = rng.choice([5, 15, 15, 30])
    energy = tuple(round(rng.random(), 3) for _ in range(24)) if rng.random() < 0.4 else None
    cfg = m.SchedulerConfig(
        tz=tz, now=now, horizon_days=horizon, work_start=work_start, work_end=min(1440, work_start + rng.choice([120, 480, 720, 900])),
        work_days=tuple(sorted(rng.sample(range(7), rng.choice([2, 5, 7, 7, 7])))), peak_start=9 * 60, peak_end=rng.choice([10, 12, 14]) * 60,
        buffer_minutes=rng.choice([10, 15, 30]), block_minutes=block, max_daily_minutes=rng.choice([45, 120, 240, 480]), slot_minutes=slot,
        lead_minutes=rng.choice([0, 15, 60]), iterations=iterations or rng.choice([3, 30, 90]), time_budget_ms=10**8, seed=rng.randrange(2**40),
        churn_horizon_hours=rng.choice([24, 48, horizon * 24]), max_branching_tasks=rng.choice([1, 4, 4, 7]),
        profiles=profiles or rng.choice([("recommended", "balanced_pacing", "front_loaded")] * 3 + [("rescue_minimal_churn",), ("rescue_sprint", "rescue_protected")]),
        velocity_cv=rng.choice([0.1, 0.25, 0.8]), energy_curve=energy, priority_first=rng.random() < 0.25,
        user_profile=UserProfile(rng.uniform(-0.4, 0.5), {"math": rng.uniform(-0.5, 0.9), "física": 0.2}, {"deep": 0.15, "short": -0.1}, energy) if rng.random() < 0.6 else None)

    def moment(lo_hours, hi_hours, step=15):
        return now.replace(minute=0) + timedelta(minutes=step * rng.randrange(int(lo_hours * 60 // step), int(hi_hours * 60 // step) + 1))

    ids = rng.sample([-3, -2, -1, *range(1, 90)], rng.randrange(1, max_tasks + 1))
    tasks = []
    for i, tid in enumerate(ids):
        deps = tuple(rng.sample(ids[:i], min(i, rng.choice([0, 0, 0, 1, 1, 2, 3]))))
        if rng.random() < 0.1:
            deps += (999, *deps[:1])                       # a prerequisite that is gone, and one listed twice
        tasks.append(m.TaskSpec(
            tid, rng.choice(TITLES), rng.choice([0, 5, 20, 45, 60, 90, 145, 300, 610]), deadline=None if rng.random() < 0.25 else moment(-10, horizon * 26),
            priority=rng.choice([1, 2, 2, 3, 3, 4]), difficulty=rng.choice([1, 2, 3]), depends_on=deps, course=rng.choice(COURSES),
            release=moment(0, horizon * 12) if rng.random() < 0.15 else None, estimate=rng.choice([None, 20, 45, 100])))
    events = []
    for i in range(rng.choice([0, 2, 6, 15])):
        start = moment(-12, horizon * 24)
        all_day = rng.random() < 0.12
        if all_day:
            start = start.replace(hour=0, minute=0)
        length = timedelta(days=rng.choice([1, 1, 2])) if all_day else timedelta(minutes=rng.choice([0, 15, 50, 90, 180, 600]))
        events.append(m.CalendarEvent(
            i + 1, start, start + length, is_all_day=all_day, transparency=rng.choice(["opaque"] * 4 + ["transparent"]), calendar_hidden=rng.random() < 0.1,
            is_study_block=rng.random() < 0.15, title=rng.choice(["Calculus EXAM", "Gym", "Lecture", "Exam: Física", ""])))
    existing = []
    for task in rng.sample(tasks, len(tasks) // 2):
        for _ in range(rng.choice([1, 1, 2])):
            start = moment(-3, horizon * 24, slot)
            existing.append((task.id, start, start + timedelta(minutes=rng.choice([block, block, 15, 40]))))
    return tasks, events, cfg, existing, rule_bindings(rng) if rules is None else rules

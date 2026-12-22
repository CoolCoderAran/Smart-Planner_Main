"""Property-based tests for the MCTS scheduler (Hypothesis): hundreds of random worlds (time zones
incl. DST and 30-minute shifts, working hours/days, buffers, busy/free/hidden/all-day events,
task DAGs with cycles, deadlines in the past and future, hard + soft Lisp rules) and, for every
option the optimizer returns, the invariants that must hold no matter what:

* no crash and no hang (bounded by the iteration budget);
* every block has a positive real duration equal to its planned minutes;
* blocks never overlap each other, and keep the configured buffer between them (in real time);
* blocks stay inside working hours and working days, never in the past;
* blocks never overlap visible busy time (timed or all-day) and keep their buffer from it;
* prerequisites finish before dependents start, and a dependent is only scheduled once every
  prerequisite is fully scheduled;
* no day exceeds the daily cap and no task gets more than it needs;
* active HARD Lisp rules are never violated (checked by an independent Python oracle).
"""
from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from hypothesis import event, given, target
from hypothesis import strategies as st

import mcts_scheduler as m
from support.samples import RULES, binding

TZS = [ZoneInfo(n) for n in ("America/New_York", "UTC", "Asia/Kolkata", "Australia/Lord_Howe", "Europe/London",
                             "America/Santiago")]
DAYS = [(2027, 3, 14), (2027, 11, 7), (2027, 3, 28), (2027, 10, 31), (2027, 4, 4), (2027, 10, 3), (2027, 9, 5),
        (2027, 6, 1), (2027, 1, 4), (2028, 2, 28)]                       # DST days in several zones, plain days, a leap Feb
COURSES = ["Math", "math", "History", "Stats", "Chem", ""]
HARD = ["no_late_math", "no_morning_math", "no_weekend_stats", "no_early_anything", "never_math", "exam_recovery"]
SOFT = ["afternoon_history", "fewer_switches", "daily_budget", "morning_stem"]
BINDINGS = {key: binding(RULES[key], rid=i + 1) for i, key in enumerate(HARD + SOFT)}


def _transitions(tz, year=2027):
    """Local dates in ``year`` on which ``tz`` changes its UTC offset (DST starts/ends)."""
    out, day = [], datetime(year, 1, 1)
    while day.year == year:
        nxt = day + timedelta(days=1)
        if day.replace(tzinfo=tz).utcoffset() != nxt.replace(tzinfo=tz).utcoffset():
            out.append((tz, day))
        day = nxt
    return out


TRANSITIONS = [t for tz in TZS for t in _transitions(tz)]


@st.composite
def worlds(draw, min_hard=0, courses=COURSES, around_dst=False):
    if around_dst:                       # the night a zone springs forward / falls back, with work hours across it
        tz, day = draw(st.sampled_from(TRANSITIONS))
        day -= timedelta(days=draw(st.integers(0, 1)))
        now = datetime(day.year, day.month, day.day, draw(st.integers(0, 1)), draw(st.sampled_from([0, 30])), tzinfo=tz)
        work_start, work_end = 0, draw(st.integers(4, 12)) * 60
    else:
        tz = draw(st.sampled_from(TZS))
        y, mo, d = draw(st.sampled_from(DAYS))
        day = datetime(y, mo, d) - timedelta(days=draw(st.integers(0, 1)))
        now = datetime(day.year, day.month, day.day, draw(st.integers(0, 23)), draw(st.sampled_from([0, 7, 30, 45])), tzinfo=tz)
        work_start = draw(st.integers(0, 14)) * 60
        work_end = min(24 * 60, work_start + draw(st.integers(2, 14)) * 60)
    horizon = draw(st.integers(1, 4))
    n = draw(st.integers(0, 5))
    tasks = []
    for i in range(1, n + 1):
        deps = tuple(sorted(draw(st.sets(st.integers(1, n + 1), max_size=2)) - {i}))        # n+1 is an unknown id
        deadline = None if draw(st.booleans()) else now + timedelta(hours=draw(st.integers(-24, 24 * 5)))
        tasks.append(m.TaskSpec(i, f"Task {i}", draw(st.integers(0, 400)), deadline=deadline,
                                priority=draw(st.integers(1, 3)), difficulty=draw(st.integers(1, 3)), depends_on=deps,
                                course=draw(st.sampled_from(courses))))
    events = []
    for j in range(draw(st.integers(0, 4))):
        start = now + timedelta(minutes=draw(st.integers(-120, horizon * 1440)))
        all_day = draw(st.integers(0, 3)) == 0
        if all_day:
            start = start.replace(hour=0, minute=0)
            end = start + timedelta(days=1)
        else:
            end = start + timedelta(minutes=draw(st.integers(15, 240)))
        events.append(m.CalendarEvent(100 + j, start=start, end=end, is_all_day=all_day,
                                      transparency=draw(st.sampled_from(["opaque", "opaque", "transparent"])),
                                      calendar_hidden=draw(st.integers(0, 3)) == 0,
                                      title=draw(st.sampled_from(["Lecture", "Chem Exam", "Practice", "Midterm exam"]))))
    hard = draw(st.lists(st.sampled_from(HARD), unique=True, min_size=min_hard, max_size=2))
    soft = draw(st.lists(st.sampled_from(SOFT), unique=True, max_size=1))
    cfg = m.SchedulerConfig(tz=tz, now=now, horizon_days=horizon, work_start=work_start, work_end=work_end,
                            work_days=tuple(sorted(draw(st.sets(st.integers(0, 6), min_size=1)))),
                            buffer_minutes=draw(st.integers(10, 30)), block_minutes=draw(st.sampled_from([25, 30, 45, 50, 60, 90])),
                            max_daily_minutes=draw(st.integers(30, 600)), iterations=30, time_budget_ms=10_000,
                            seed=draw(st.integers(0, 2 ** 16)))
    return SimpleNamespace(tz=tz, now=now, cfg=cfg, tasks=tasks, events=events, hard=hard, soft=soft)


def run(world):
    rules = [BINDINGS[k] for k in world.hard + world.soft]
    return m.optimize(world.tasks, world.events, world.cfg, rules=rules)


def parse(block):
    return datetime.fromisoformat(block["start"]), datetime.fromisoformat(block["end"])


def violates(rule, block, task, world, day0):
    start, _end = parse(block)
    local = start.astimezone(world.tz)
    hour = local.hour + local.minute / 60
    course = (task.course or "").lower()
    if rule == "no_late_math":
        return course == "math" and hour >= 19.0
    if rule == "no_morning_math":
        return course == "math" and hour < 12.0
    if rule == "no_weekend_stats":
        return course == "stats" and local.weekday() >= 5
    if rule == "no_early_anything":
        return hour < 10.0
    if rule == "never_math":
        return course == "math"
    if rule == "exam_recovery":
        s = m._to_abs(start, world.cfg, day0)
        for ev in world.events:
            if ev.is_all_day or "exam" not in ev.title.lower():
                continue
            e_start, e_end = m._to_abs(ev.start, world.cfg, day0), m._to_abs(ev.end, world.cfg, day0)
            on_day = e_start // 1440 <= s // 1440 <= (e_end - 1) // 1440
            if on_day and 0 <= s - e_end < 30:
                return True
        return False
    raise AssertionError(rule)


@given(worlds())
def test_every_option_satisfies_every_scheduling_invariant(world):
    check_invariants(world)


@given(worlds(min_hard=1, courses=["Math", "math", "Stats", "History"]))
def test_active_hard_rules_are_never_violated(world):
    """Same invariants, but every world has at least one hard rule and mostly the courses those
    rules target, so the pruning is exercised on every example."""
    check_invariants(world)


@given(worlds(around_dst=True))
def test_blocks_scheduled_across_dst_transitions_keep_every_invariant(world):
    """Regression for the spring-forward double booking: the skipped hour used to be free time."""
    check_invariants(world)


def check_invariants(world):
    result = run(world)
    cfg, day0 = world.cfg, world.now.astimezone(world.tz).date()
    by_id = {t.id: t for t in world.tasks}
    need = {t.id: sum(m.split_chunks(t.remaining_minutes, cfg.block_minutes, cfg.max_daily_minutes))
            for t in world.tasks if t.remaining_minutes > 0}
    busy = [(ev.start, ev.end) for ev in world.events
            if not ev.calendar_hidden and ev.transparency == "opaque" and not ev.is_all_day]
    busy_days = {ev.start.astimezone(world.tz).date() for ev in world.events
                 if not ev.calendar_hidden and ev.transparency == "opaque" and ev.is_all_day}
    assert result.options and 0.0 <= result.reward <= 1.0
    scheduled = len(result.options[0]["blocks"])
    event(f"blocks scheduled: {'0' if not scheduled else '1-4' if scheduled < 5 else '5+'}")
    event(f"hard rules active: {len(world.hard)}")
    target(float(scheduled), label="blocks scheduled")          # steer generation toward busy, constrained weeks
    for option in result.options:
        blocks = sorted(option["blocks"], key=lambda b: parse(b)[0])
        unscheduled = {u["task_id"] for u in option["unscheduled"]}
        per_day, per_task, first, last = {}, {}, {}, {}
        for b in blocks:
            s, e = parse(b)
            ls, le = s.astimezone(world.tz), e.astimezone(world.tz)
            assert e > s and round((e - s).total_seconds() / 60) == b["minutes"] > 0, b       # real time == planned minutes
            assert s >= world.now, b                                                          # never in the past
            assert ls.weekday() in cfg.work_days and ls.date() == le.date(), b
            assert cfg.work_start <= ls.hour * 60 + ls.minute and le.hour * 60 + le.minute <= cfg.work_end, b
            assert ls.date() not in busy_days, b
            for bs, be in busy:
                assert e + timedelta(minutes=cfg.buffer_minutes) <= bs or s >= be + timedelta(minutes=cfg.buffer_minutes), b
            per_day[ls.date()] = per_day.get(ls.date(), 0) + b["minutes"]
            per_task[b["task_id"]] = per_task.get(b["task_id"], 0) + b["minutes"]
            first.setdefault(b["task_id"], s)
            last[b["task_id"]] = max(last.get(b["task_id"], e), e)
            task = by_id[b["task_id"]]
            for rule in world.hard:
                assert not violates(rule, b, task, world, day0), (rule, b)
        for (_s1, e1), (s2, _e2) in zip(map(parse, blocks), map(parse, blocks[1:])):
            assert s2 >= e1 + timedelta(minutes=cfg.buffer_minutes)                          # no overlap, buffer kept
        assert all(minutes <= cfg.max_daily_minutes for minutes in per_day.values())
        assert all(per_task[t] <= need[t] for t in per_task)
        for tid, start in first.items():
            for dep in by_id[tid].depends_on:
                if dep in need:                                                                # a real, unfinished prerequisite
                    assert dep not in unscheduled and dep in last and last[dep] <= start, (tid, dep)


@given(worlds())
def test_the_search_is_deterministic_for_a_seed_and_iteration_budget(world):
    a, b = run(world), run(world)
    assert [o["blocks"] for o in a.options] == [o["blocks"] for o in b.options]


@given(worlds())
def test_the_risk_forecast_never_crashes_and_probabilities_are_bounded(world):
    import crisis_recovery as cr
    f = cr.forecast(world.tasks, world.events, world.cfg, sustainable_minutes=180)
    assert all(0.0 <= d["probability"] <= 1.0 for d in f["deadlines"])
    assert f["summary"]["at_risk"] <= len(world.tasks)

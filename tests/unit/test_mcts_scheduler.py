"""MCTS scheduler (backend/mcts_scheduler.py) without rules: prerequisites, hidden calendars,
all-day busy vs free, working hours/days, buffers, churn, alternatives, calibration, budgets,
release times, energy curves, determinism, ties, empty/overloaded inputs, cycles and DST."""
import random
from datetime import datetime, timedelta

import pytest

import mcts_scheduler
from mcts_scheduler import CalendarEvent, SchedulerConfig, TaskSpec, optimize, split_chunks
from support.perf import cpu_clock
from support.samples import NEW_YORK as TZ
from support.weeks import random_week

NOW = datetime(2026, 12, 21, 7, 0, tzinfo=TZ)          # Monday 07:00 local


def cfg(**kw):
    base = dict(tz=TZ, now=NOW, horizon_days=7, iterations=300, time_budget_ms=2000, seed=11,
                work_start=9 * 60, work_end=18 * 60, peak_start=9 * 60, peak_end=12 * 60,
                buffer_minutes=15, block_minutes=60, max_daily_minutes=300)
    base.update(kw)
    return SchedulerConfig(**base)


def at(day, hour, minute=0, base=NOW):
    return (base + timedelta(days=day)).replace(hour=hour, minute=minute, second=0, microsecond=0)


def spans(option, task_id=None):
    return [(datetime.fromisoformat(b["start"]), datetime.fromisoformat(b["end"]))
            for b in option["blocks"] if task_id is None or b["task_id"] == task_id]


# --------------------------------------------------------------------------- prerequisites
def test_prerequisites_finish_before_dependents_start_even_when_the_dependent_is_more_urgent():
    tasks = [TaskSpec(2, "Exam prep", 180, deadline=at(3, 17), priority=1, difficulty=3, depends_on=(1,)),
             TaskSpec(1, "Read chapters", 120, deadline=at(5, 17), priority=3, difficulty=1),
             TaskSpec(3, "Problem set", 120, deadline=at(4, 17), priority=2, depends_on=(1, 2))]
    result = optimize(tasks, [], cfg())
    assert result.options
    for option in result.options:
        end1 = max(e for _s, e in spans(option, 1))
        end2 = max(e for _s, e in spans(option, 2))
        assert option["components"]["prereq"] == 1.0
        assert end1 <= min(s for s, _e in spans(option, 2))
        assert max(end1, end2) <= min(s for s, _e in spans(option, 3))
        assert not option["unscheduled"]


def test_a_plan_in_the_wrong_order_gets_no_points_for_order():
    """The search never makes such a plan. Should it ever, the score has to say so."""
    problem = mcts_scheduler.build_problem([TaskSpec(1, "Read", 120), TaskSpec(2, "Exam prep", 60, depends_on=(1,))], [], cfg())[0]
    problem.tasks[2].deps += (99,)                      # not part of this plan: doesn't count

    def points(*hours):
        state = problem.initial_state()
        state.placements = [(task, 0, hour * 60, hour * 60 + 60) for task, hour in hours]
        return mcts_scheduler.evaluate(problem, state, mcts_scheduler.PROFILES["recommended"]["weights"])[1]["prereq"]
    assert points((1, 9), (1, 11), (2, 13)) == 1.0
    assert points((1, 9), (2, 11), (1, 13)) == 0.0      # before the second half is done
    assert points((1, 9), (2, 11)) == 0.0               # the second half has no time at all


def test_a_dependency_cycle_never_hangs_and_leaves_both_tasks_unscheduled():
    result = optimize([TaskSpec(1, "A", 60, depends_on=(2,)), TaskSpec(2, "B", 60, depends_on=(1,))], [],
                      cfg(horizon_days=3))
    assert result.options[0]["blocks"] == []
    assert {u["task_id"] for u in result.options[0]["unscheduled"]} == {1, 2}
    assert any("could not be fully scheduled" in w for w in result.warnings)


def test_unknown_and_finished_prerequisites_do_not_block():
    result = optimize([TaskSpec(1, "Report", 60, depends_on=(99,)), TaskSpec(2, "Done already", 0),
                       TaskSpec(3, "After done", 60, depends_on=(2,))], [], cfg(horizon_days=2))
    assert {b["task_id"] for b in result.options[0]["blocks"]} == {1, 3}


# --------------------------------------------------------------------------- calendars
def test_hidden_calendars_are_ignored_for_busy_time():
    blocker = dict(start=at(1, 8), end=at(1, 19), transparency="opaque")
    essay = [TaskSpec(1, "Essay", 240, deadline=at(1, 23), priority=1)]
    only_tue = cfg(horizon_days=2, work_days=(1,))
    hidden = optimize(essay, [CalendarEvent(1, calendar_hidden=True, **blocker)], only_tue)
    visible = optimize(essay, [CalendarEvent(1, calendar_hidden=False, **blocker)], only_tue)
    assert sum(b["minutes"] for b in hidden.options[0]["blocks"]) == 240 and hidden.options[0]["late_blocks"] == 0
    assert visible.options[0]["blocks"] == [] and visible.options[0]["unscheduled"][0]["minutes"] == 240


def test_opaque_all_day_events_block_the_day_but_transparent_ones_do_not():
    project = [TaskSpec(1, "Project", 600, deadline=at(6, 18), priority=2)]
    busy_day = CalendarEvent(1, start=at(1, 0), end=at(2, 0), is_all_day=True, transparency="opaque")
    free_day = CalendarEvent(2, start=at(2, 0), end=at(3, 0), is_all_day=True, transparency="transparent")
    result = optimize(project, [busy_day, free_day], cfg(max_daily_minutes=120))
    days_used = {datetime.fromisoformat(b["start"]).date() for b in result.options[0]["blocks"]}
    metrics = {m["date"]: m for m in result.options[0]["day_metrics"]}
    assert at(1, 0).date() not in days_used
    assert metrics[at(1, 0).date().isoformat()]["capacity_minutes"] == 0
    assert metrics[at(2, 0).date().isoformat()]["capacity_minutes"] > 0


def test_an_all_day_event_without_an_end_takes_one_day():
    """Some calendars send the same day as start and end."""
    project = [TaskSpec(1, "Project", 600, deadline=at(6, 18), priority=2)]
    exam = CalendarEvent(1, start=at(1, 0), end=at(1, 0), is_all_day=True)
    result = optimize(project, [exam], cfg(max_daily_minutes=120))
    days = {start.date() for start, _end in spans(result.options[0])}
    assert at(1, 0).date() not in days and {at(0, 0).date(), at(2, 0).date()} <= days


def test_a_fully_booked_calendar_schedules_nothing_and_says_so():
    busy = [CalendarEvent(1, start=NOW.replace(hour=0), end=NOW.replace(hour=0) + timedelta(days=3))]
    result = optimize([TaskSpec(1, "A", 60)], busy, cfg(horizon_days=3))
    assert result.options[0]["blocks"] == []
    assert result.options[0]["unscheduled"] == [{"task_id": 1, "title": "A", "minutes": 60}]
    assert result.warnings == ["1 task(s) could not be fully scheduled in the 3-day window."]


def test_no_tasks_is_a_valid_empty_plan():
    result = optimize([], [], cfg())
    assert result.best == "recommended" and result.options[0]["blocks"] == [] and result.options[0]["unscheduled"] == []
    assert result.warnings == [] and 0.0 <= result.reward <= 1.0


def test_working_hours_working_days_and_buffers_hold_everywhere():
    events = [CalendarEvent(1, start=at(0, 10), end=at(0, 11)), CalendarEvent(2, start=at(1, 13), end=at(1, 14, 30))]
    many = [TaskSpec(i, f"Task {i}", 150, deadline=at(6, 17), priority=1 + i % 3) for i in range(1, 6)]
    c = cfg(work_days=(0, 1, 2, 3, 4), buffer_minutes=20)
    result = optimize(many, events, c)
    bad = []
    for option in result.options:
        sp = sorted(spans(option))
        if not sp:
            bad.append("empty")
        for s, e in sp:
            if s.weekday() not in c.work_days:
                bad.append(("weekday", s))
            if not (9 * 60 <= s.hour * 60 + s.minute and e.hour * 60 + e.minute <= 18 * 60):
                bad.append(("hours", s))
            if s.date() != e.date():
                bad.append(("spans days", s))
            for event in events:
                if not (e + timedelta(minutes=20) <= event.start or s >= event.end + timedelta(minutes=20)):
                    bad.append(("buffer", s))
        for (_s1, e1), (s2, _e2) in zip(sp, sp[1:]):
            if s2 < e1 + timedelta(minutes=20):
                bad.append(("gap", s2))
    assert not bad, bad[:3]


def test_a_buffer_below_the_10_minute_minimum_is_rejected():
    with pytest.raises(ValueError):
        optimize([TaskSpec(1, "x", 60)], [], cfg(buffer_minutes=5))


# --------------------------------------------------------------------------- placement quality
def test_own_study_blocks_are_movable():
    study = CalendarEvent(10, start=at(0, 9), end=at(0, 18), is_study_block=True, task_id=1)
    result = optimize([TaskSpec(1, "Revise", 60, deadline=at(0, 17), priority=1)], [study], cfg(horizon_days=1))
    assert result.options[0]["blocks"]


def test_feasible_deadlines_are_met_and_impossible_ones_are_flagged():
    feasible = optimize([TaskSpec(1, "Lab", 120, deadline=at(1, 12), priority=1)], [], cfg())
    assert feasible.options[0]["late_blocks"] == 0 and feasible.options[0]["components"]["deadline"] == 1.0
    late = optimize([TaskSpec(1, "Overdue", 60, deadline=at(-1, 12), priority=1)], [], cfg())
    assert late.options[0]["late_blocks"] == 1 and any("past its deadline" in w for w in late.warnings)


def test_hard_tasks_land_in_peak_hours():
    hard = optimize([TaskSpec(1, "Hard proofs", 120, deadline=at(3, 18), priority=1, difficulty=3)], [], cfg())
    assert all(b["in_peak"] for b in hard.options[0]["blocks"])


def test_minimal_churn_keeps_an_existing_near_block_where_it_is():
    kept = optimize([TaskSpec(1, "Essay", 60, deadline=at(4, 18), priority=2)], [], cfg(),
                    existing_blocks=[(1, at(0, 15), at(0, 16))])
    rec = next(o for o in kept.options if o["key"] == "recommended")
    assert rec["moved_near_blocks"] == 0
    assert (rec["blocks"][0]["start"], rec["blocks"][0]["end"]) == (at(0, 15).isoformat(), at(0, 16).isoformat())


def test_blocks_from_before_a_lower_daily_limit_are_spread_out_again():
    tasks = [TaskSpec(i, f"Task {i}", 60) for i in (1, 2, 3)]
    today = [(1, at(0, 9), at(0, 10)), (2, at(0, 11), at(0, 12)), (3, at(0, 13), at(0, 14))]
    result = optimize(tasks, [], cfg(max_daily_minutes=120), existing_blocks=today)
    for option in result.options:
        per_day = [sum(b["minutes"] for b in option["blocks"] if b["start"][:10] == at(d, 0).date().isoformat()) for d in range(7)]
        assert max(per_day) <= 120 and sum(per_day) == 180


def test_release_time_is_respected():
    start = datetime(2027, 1, 4, 8, 0, tzinfo=TZ)
    release = start + timedelta(days=2, hours=2)
    c = cfg(now=start, horizon_days=7, work_end=21 * 60, max_daily_minutes=240, iterations=200, seed=3)
    res = optimize([TaskSpec(9, "Review: Bio", 30, deadline=start + timedelta(days=3), release=release)], [], c)
    starts = [datetime.fromisoformat(b["start"]) for b in res.options[0]["blocks"]]
    assert starts and all(s >= release for s in starts)


def test_energy_curve_steers_the_reward():
    start = datetime(2027, 1, 4, 8, 0, tzinfo=TZ)
    curve = tuple(1.0 if 18 <= h <= 20 else 0.1 for h in range(24))
    tasks = [TaskSpec(1, "Hard proof", 100, priority=1, difficulty=3, deadline=start + timedelta(days=1, hours=23))]
    base = dict(now=start, horizon_days=2, work_end=21 * 60, max_daily_minutes=240, iterations=200, seed=3,
                block_minutes=50)
    plain = optimize(tasks, [], cfg(**base))
    tuned = optimize(tasks, [], cfg(energy_curve=curve, **base))
    hours = lambda r: [datetime.fromisoformat(b["start"]).hour for b in r.options[0]["blocks"]]  # noqa: E731
    assert max(hours(plain)) < 12                                     # default peak window: mornings
    assert all(18 <= h <= 20 for h in hours(tuned))                    # learned energy: the student's evenings
    assert tuned.options[0]["components"]["peak"] == 1.0


def test_identical_tasks_are_tie_broken_by_id():
    result = optimize([TaskSpec(i, "Same", 50, deadline=at(1, 17)) for i in (3, 1, 2)], [], cfg(iterations=60))
    order = [b["task_id"] for b in sorted(result.options[0]["blocks"], key=lambda b: b["start"])]
    assert order == [1, 2, 3]


def test_priority_first_orders_by_priority_before_deadline():
    tasks = [TaskSpec(1, "Low but soon", 60, deadline=at(1, 17), priority=3),
             TaskSpec(2, "Urgent later", 60, deadline=at(3, 17), priority=1)]
    deadline_first, *_ = mcts_scheduler.build_problem(tasks, [], cfg())
    sprint, *_ = mcts_scheduler.build_problem(tasks, [], cfg(priority_first=True))
    assert sorted(deadline_first.tasks, key=deadline_first.urgency_key) == [1, 2]
    assert sorted(sprint.tasks, key=sprint.urgency_key) == [2, 1]


# --------------------------------------------------------------------------- alternatives, metrics, budgets
def test_time_budget_metrics_and_option_shape(monkeypatch):
    cpu_clock(monkeypatch, mcts_scheduler)
    fifteen = [TaskSpec(i, f"T{i}", 90 + 30 * (i % 4), deadline=at(2 + i % 5, 17), priority=1 + i % 3,
                        difficulty=1 + i % 3, depends_on=((i - 1,) if i % 3 == 0 else ())) for i in range(1, 16)]
    result = optimize(fifteen, [], cfg(iterations=100000, time_budget_ms=250, horizon_days=14))
    assert result.elapsed_ms < 600, result.elapsed_ms
    assert result.iterations > 0 and 0.0 <= result.reward <= 1.0
    assert result.options[0]["key"] == "recommended" == result.best
    for o in result.options:
        assert len(o["day_metrics"]) == 14
        assert {"scheduled_minutes", "capacity_minutes", "load_ratio", "risk", "risk_level"} <= set(o["day_metrics"][0])
        assert set(o["components"]) == {"deadline", "prereq", "peak", "balance", "churn", "earliness", "calibration"}


def test_deterministic_for_a_fixed_seed_and_iteration_budget():
    seven = [TaskSpec(i, f"T{i}", 100, deadline=at(1 + i % 4, 17), priority=1 + i % 3) for i in range(1, 8)]
    a = optimize(seven, [], cfg(iterations=200, time_budget_ms=10_000))
    b = optimize(seven, [], cfg(iterations=200, time_budget_ms=10_000))
    assert [o["blocks"] for o in a.options] == [o["blocks"] for o in b.options]


def test_the_starting_schedules_are_built_once_not_once_per_alternative(monkeypatch):
    """With 60 tasks they took three quarters of the time budget, so the search itself barely ran."""
    monkeypatch.setenv("USE_GO_ENGINE", "0")
    built = []
    greedy = mcts_scheduler._greedy
    monkeypatch.setattr(mcts_scheduler, "_greedy", lambda problem, strategy, *a: built.append(strategy) or greedy(problem, strategy, *a))
    tasks = [TaskSpec(i, f"T{i}", 100, deadline=at(1 + i % 4, 17)) for i in range(1, 5)]
    result = optimize(tasks, [], cfg(iterations=9), existing_blocks=[(1, at(1, 10), at(1, 11))])
    assert result.iterations == 9 and sorted(built) == ["balanced", "earliest", "earliest", "peak"]      # + "keep what is there"


@pytest.mark.parametrize("seed", range(12))
def test_the_running_list_of_tasks_that_can_go_next_matches_its_definition(seed):
    tasks, events, config, existing, rules = random_week(seed)
    problem, day0, now_abs, _ = mcts_scheduler.build_problem(tasks, events, config, rules)
    rng = random.Random(seed)
    for _ in range(5):
        state, given_up = problem.initial_state(), set()
        while True:
            left = {tid for tid, t in problem.tasks.items() if state.progress[tid] < len(t.chunks)}
            expected = [tid for tid, t in problem.tasks.items()
                        if tid in left and tid not in given_up and not left & {d for d in t.deps if d in problem.tasks}]
            assert state.avail == expected
            if not expected:
                break
            tid = rng.choice(expected)
            if not problem.place(state, tid, rng.choice(problem.strategies)):
                given_up.add(tid)
        assert len({(t, i) for t, i, _s, _e in state.placements}) == len(state.placements)


def test_two_or_three_distinct_named_alternatives():
    three = [TaskSpec(1, "Midterm review", 360, deadline=at(6, 17), priority=1, difficulty=3),
             TaskSpec(2, "Essay", 240, deadline=at(6, 17), priority=2),
             TaskSpec(3, "Reading", 180, deadline=at(6, 17), priority=3, difficulty=1)]
    result = optimize(three, [], cfg(iterations=600))
    labels = [o["label"] for o in result.options]
    signatures = {tuple((b["task_id"], b["start"]) for b in o["blocks"]) for o in result.options}
    assert labels[0] == "Recommended" and 2 <= len(labels) <= 3
    assert set(labels[1:]) <= {"Balanced Pacing", "Front-Loaded Before Exams"} and len(signatures) == len(labels), labels


@pytest.mark.parametrize("minutes, block, cap, chunks", [
    (130, 50, 240, [50, 50, 30]), (105, 50, 240, [50, 55]), (5, 50, 240, [15]), (60, 50, 40, [40, 20]),
    (51, 50, 240, [55]), (0, 50, 240, [15])])
def test_split_chunks_merges_tiny_tails_and_has_a_15_minute_floor(minutes, block, cap, chunks):
    assert split_chunks(minutes, block, cap) == chunks


def test_uncertain_estimates_score_lower_calibration_for_a_deadline_hugging_plan():
    tight = [TaskSpec(1, "Essay", 240, deadline=at(0, 15), priority=1)]
    reliable = optimize(tight, [], cfg(horizon_days=1, velocity_cv=0.05))
    shaky = optimize(tight, [], cfg(horizon_days=1, velocity_cv=1.0))
    assert 0.0 <= shaky.options[0]["components"]["calibration"] < reliable.options[0]["components"]["calibration"] <= 1.0


# --------------------------------------------------------------------------- daylight saving time
def test_a_block_time_skipped_by_spring_forward_becomes_a_real_instant():
    dst_cfg = cfg(now=datetime(2027, 3, 13, 7, 0, tzinfo=TZ))
    day0 = dst_cfg.now.date()
    spring = mcts_scheduler._abs_to_dt(1 * 24 * 60 + 2 * 60 + 30, dst_cfg, day0)     # 2027-03-14 02:30 doesn't exist
    assert (spring.hour, spring.minute, spring.utcoffset()) == (3, 30, timedelta(hours=-4)), spring
    normal = mcts_scheduler._abs_to_dt(1 * 24 * 60 + 10 * 60, dst_cfg, day0)
    assert (normal.hour, normal.minute) == (10, 0)


@pytest.mark.parametrize("now", [datetime(2027, 3, 14, 0, 0, tzinfo=TZ), datetime(2027, 11, 7, 0, 0, tzinfo=TZ)],
                         ids=["spring-forward", "fall-back"])
def test_blocks_around_dst_transitions_never_overlap_in_real_time(now):
    """Regression: on spring-forward day a block was placed in the skipped 02:00 hour, which is the
    same real instant as 03:00, so two study blocks were double-booked."""
    c = cfg(now=now, horizon_days=1, work_start=0, work_end=6 * 60, buffer_minutes=10, block_minutes=50,
            max_daily_minutes=360, lead_minutes=0, iterations=80)
    result = optimize([TaskSpec(1, "Night owl essay", 300, deadline=now + timedelta(days=1))], [], c)
    real = sorted(spans(result.options[0]))
    assert real, "something is scheduled across the transition"
    assert all(e > s for s, e in real)
    assert all(b_start >= a_end for (_a, a_end), (b_start, _b) in zip(real, real[1:]))


def test_dst_skipped_and_repeated_hours_are_not_free_time():
    spring = cfg(now=datetime(2027, 3, 14, 0, 0, tzinfo=TZ), horizon_days=2)
    fall = cfg(now=datetime(2027, 11, 7, 0, 0, tzinfo=TZ), horizon_days=2)
    assert mcts_scheduler.dst_unavailable(spring, spring.now.date()) == [(120, 180)]       # 02:00-03:00 doesn't exist
    assert mcts_scheduler.dst_unavailable(fall, fall.now.date()) == [(60, 120)]            # 01:00-02:00 happens twice
    assert mcts_scheduler.dst_unavailable(cfg(), NOW.date()) == []

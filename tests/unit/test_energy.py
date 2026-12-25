"""Today by energy (backend/energy.py): what a low, an okay and a high day do to the study blocks of today, and what a plan of the
week may still change then. That the promises hold in any week is tested in tests/property/test_energy_invariants.py."""
from datetime import datetime, timedelta

import pytest

import energy
import mcts_scheduler as m
from support.samples import NEW_YORK as TZ
from support.samples import RULES, binding

NOW = datetime(2027, 1, 4, 10, 0, tzinfo=TZ)                # a Monday
TONIGHT = datetime(2027, 1, 5, tzinfo=TZ)


def when(hour, day=0):
    return datetime(2027, 1, 4, int(hour), round(hour % 1 * 60), tzinfo=TZ) + timedelta(days=day)


def task(number, minutes=45, due=None, **kw):
    return m.TaskSpec(number, f"Task {number}", minutes, deadline=due, **kw)


def block(number, hour, minutes, day=0):
    """A block of a task. Its id on the calendar is a hundred times the number of the task, plus the day."""
    start = when(hour, day)
    return energy.Block(number, start, start + timedelta(minutes=minutes), 100 * number + day)


def event(hour, hours, day=0, **kw):
    return m.CalendarEvent(id=None, start=when(hour, day), end=when(hour, day) + timedelta(hours=hours), title="Class", **kw)


def config(**kw):
    return m.SchedulerConfig(**{**dict(tz=TZ, now=NOW, horizon_days=7, work_start=8 * 60, work_end=22 * 60, max_daily_minutes=240, seed=5), **kw})


def plan(level, tasks, blocks=(), events=(), rules=(), **cfg):
    return energy.replan(level, tasks, list(events), list(blocks), config(**cfg), rules)


def new_places(day):
    return [now for was, now in day.changes if now]


# --------------------------------------------------------------------------- low
def test_a_low_day_keeps_about_half_and_the_heaviest_block_moves():
    day = plan("low", [task(1, 15), task(2, 20), task(3, 45)], [block(1, 14, 15), block(2, 15, 20), block(3, 16, 45)])
    assert (day.before, day.after, len(day.changes)) == (80, 35, 1)
    was, now = day.changes[0]
    assert was == block(3, 16, 45) and now.id == was.id and now.minutes == 45 and now.start >= TONIGHT


def test_half_is_not_to_the_minute():
    """35 of 65 minutes are half enough: nothing else has to go."""
    day = plan("low", [task(1, 15), task(2, 20), task(3, 30)], [block(1, 14, 15), block(2, 15, 20), block(3, 16, 30)])
    assert day.after == 35 and [now.task for now in new_places(day)] == [3]


def test_of_two_equal_blocks_the_harder_one_moves():
    day = plan("low", [task(1, 40, difficulty=3), task(2, 40, difficulty=1)], [block(1, 14, 40), block(2, 16, 40)])
    assert [now.task for now in new_places(day) if now.start >= TONIGHT] == [1]


def test_what_is_due_today_stays_in_short_blocks_with_breaks_in_between():
    day = plan("low", [task(1, 60, due=when(23.9))], [block(1, 17, 60)])
    pieces = sorted(new_places(day), key=lambda b: b.start)
    assert (day.before, day.after, day.why) == (60, 60, "due")
    assert [b.minutes for b in pieces] == [25, 35] and pieces[0].start == when(17) and [b.id for b in pieces] == [100, None]
    assert timedelta(minutes=15) <= pieces[1].start - pieces[0].end <= timedelta(minutes=30)


def test_a_block_of_an_odd_length_is_not_cut():
    """The scheduler counts in steps of five minutes, and a low day never gets longer, not even by one."""
    day = plan("low", [task(1, 60, due=when(23.9))], [block(1, 17, 59)])
    assert not day.changes and day.after == 59


def test_a_long_block_stays_whole_if_its_pieces_would_be_scattered():
    """There is time again from half past eight on, but that is no place for the second half of something that began at five."""
    day = plan("low", [task(1, 60, due=when(23.9))], [block(1, 17, 60)], [event(17.75, 2.5)])
    assert not day.changes and day.why == "due"
    assert len(plan("low", [task(1, 60, due=when(23.9))], [block(1, 17, 60)], [event(17.75, 0.5)]).changes) == 2


def test_nothing_moves_past_its_deadline_or_into_the_hour_before():
    tasks = [task(1, 45, due=when(9, day=1)), task(2, 45, due=when(20, day=5))]
    day = plan("low", tasks, [block(1, 18, 45), block(2, 14, 45)])
    assert {now.task for now in new_places(day) if now.start >= TONIGHT} == {2}
    alone = plan("low", tasks[:1], [block(1, 18, 45)])
    assert alone.why == "stuck" and alone.after == 45 and all(now.start < TONIGHT for now in new_places(alone))
    later = plan("low", [task(1, 45, due=when(9.5, day=1))], [block(1, 18, 45)])
    assert later.after == 25 and max(now.end for now in new_places(later)) <= when(8.5, day=1)    # with half an hour more there is room


def test_what_is_long_overdue_may_wait_another_day():
    day = plan("low", [task(1, 45, due=when(9, day=-3)), task(2, 30)], [block(1, 14, 45), block(2, 16, 30)])
    assert [now.task for now in new_places(day)] == [1]


def test_a_task_stays_in_front_of_the_one_that_needs_it():
    tasks = [task(1, 45), task(2, 45, depends_on=(1,)), task(3, 15)]
    before = [block(1, 14, 45), block(2, 9, 45, day=1), block(3, 16, 15)]
    def moves(some):
        return {now.task for now in new_places(plan("low", some, before, work_start=9 * 60)) if now.start >= TONIGHT}
    assert moves(tasks) == {3} and moves([task(1, 45), task(2, 45), task(3, 15)]) == {1}


def test_a_day_that_is_full_with_it_takes_nothing_more():
    others = [block(9, 10, 100, day=d) for d in (1, 2, 3, 5, 6)]
    day = plan("low", [task(1, 45), task(2, 30), task(9, 500)], [block(1, 14, 45), block(2, 16, 30), *others], max_daily_minutes=120)
    assert [(now.task, now.start.date()) for now in new_places(day)] == [(1, when(0, day=4).date())]


def test_a_block_that_fits_nowhere_as_a_whole_moves_in_two():
    gaps = [event(8, 13, day=d) for d in range(1, 7)]                       # an hour is free, from 9 to 10 PM
    day = plan("low", [task(1, 60), task(2, 45)], [block(1, 14, 60), block(2, 16, 45)], gaps)
    moved = [now for now in new_places(day) if now.start >= TONIGHT]
    assert [now.minutes for now in moved] == [30, 30] and [now.id for now in moved] == [100, None] and day.after == 45


def test_the_only_thing_of_the_day_is_started_today_if_it_is_long():
    day = plan("low", [task(1, 60)], [block(1, 14, 60)])
    first, rest = sorted(new_places(day), key=lambda b: b.start)
    assert (day.before, day.after) == (60, 25) and first == block(1, 14, 60)._replace(end=when(14) + timedelta(minutes=25))
    assert rest.start >= TONIGHT and (rest.minutes, rest.id) == (35, None)


@pytest.mark.parametrize("blocks, why", [
    ([(1, 14, 30)], "light"), ([(1, 14, 35)], "light"), ([(1, 14, 15), (2, 15, 15)], "light"), ([], "empty"), ([(1, 14, 45, 1)], "empty")])
def test_a_light_day_stays_as_it_is(blocks, why):
    day = plan("low", [task(1), task(2), task(3, 0)], [block(3, 20, 45, day=2)] + [block(*b) for b in blocks])
    assert not day.changes and day.why == why and day.after == day.before


def test_the_block_of_a_finished_task_is_nobodys_business():
    """The scheduler doesn't list it any more. It takes time, so it counts, but it isn't moved."""
    day = plan("low", [task(1, 45), task(2, 30)], [block(1, 14, 45), block(2, 16, 30), block(7, 18, 45)])
    assert day.before == 120 and all(was.task != 7 for was, _now in day.changes if was)
    assert plan("low", [], [block(7, 18, 45)]).why == "empty"


# --------------------------------------------------------------------------- okay
def test_an_okay_day_stays_as_it_is_planned():
    blocks = [block(1, 14, 60), block(2, 16, 45, day=1)]
    assert plan("okay", [task(1, 60), task(2, 45), task(3, 90, due=when(12, day=1))], blocks) == energy.Day(60, 60, [], "", False)


# --------------------------------------------------------------------------- high
def test_a_high_day_keeps_everything_and_adds_the_most_important_work():
    tasks = [task(1, 60), task(2, 120, due=when(20, day=3), priority=1), task(3, 60, priority=3), task(4, 60, due=when(20, day=2))]
    day = plan("high", tasks, [block(1, 14, 60)])
    assert (day.before, day.after, day.why) == (60, 120, "")                # half of it would be less than an hour
    assert [(was, now.task, now.minutes, now.start < TONIGHT) for was, now in day.changes] == [(None, 2, 60, True)]


def test_a_long_day_gets_half_as_much_again_in_up_to_three_blocks():
    tasks = [task(i, 200, priority=i - 1) for i in (2, 3, 4)] + [task(1, 200)]
    day = plan("high", tasks, [block(1, 11, 100), block(1, 14, 100)._replace(id=150)], max_daily_minutes=480)
    assert (day.before, day.after) == (200, 300) and [now.task for now in new_places(day)] == [2, 3]


def test_what_is_due_today_comes_before_what_is_important():
    day = plan("high", [task(1, 60, priority=1), task(2, 60, due=when(23.9), priority=3)], [block(9, 14, 30)])
    assert [now.task for now in new_places(day)] == [2]


def test_what_is_pulled_into_today_is_taken_off_the_later_blocks():
    def pull(minutes):
        day = plan("high", [task(1, minutes)], [block(1, 14, minutes, day=2)])
        return [(was and was.id, now.id, now.minutes, now.start < TONIGHT) for was, now in day.changes]
    assert pull(90) == [(102, 102, 30, False), (None, None, 60, True)]      # the last half an hour stays there
    assert pull(70) == [(102, 102, 15, False), (None, None, 60, True)]      # ten minutes become a block that is worth it
    assert pull(65) == [(102, 102, 60, True)]                               # and five are not: the block itself comes to today
    assert pull(45) == [(102, 102, 45, True)]


def test_the_last_of_several_later_blocks_goes_first():
    day = plan("high", [task(1, 120)], [block(1, 14, 40, day=1), block(1, 14, 40, day=2), block(1, 14, 40, day=3)])
    # An hour was pulled: the third block is the one of today now, and the second is shorter.
    assert {(was and was.id, now.id, now.minutes, now.start < TONIGHT) for was, now in day.changes} == {(103, 103, 60, True), (102, 102, 20, False)}
    day = plan("high", [task(1, 60)], [block(1, 14, 30, day=1), block(1, 14, 30, day=2)])
    assert {(was.id, now and now.minutes) for was, now in day.changes} == {(102, 60), (101, None)}      # both are covered by one hour today


def test_a_high_day_stays_within_the_students_own_limit():
    begun = m.CalendarEvent(id=1, start=when(9.5), end=when(10.25), title="Study: Task 1", is_study_block=True)
    tasks = [task(1, 300), task(2, 300)]
    assert plan("high", tasks, [block(1, 14, 60)], max_daily_minutes=90).after == 90
    assert plan("high", tasks, [block(1, 14, 60)], [begun], max_daily_minutes=150).after == 105
    full = plan("high", tasks, [block(1, 14, 60)], [begun], max_daily_minutes=110)
    assert (full.why, full.changes) == ("limit", [])


def test_a_big_task_gets_no_quarter_of_an_hour():
    small, big = task(2, 20, priority=3), task(3, 300, priority=1)
    day = plan("high", [task(1, 220), big, small], [block(1, 14, 220)])      # twenty minutes are left of the daily limit
    assert [(now.task, now.minutes) for now in new_places(day)] == [(2, 20)]


@pytest.mark.parametrize("tasks, events, why", [
    ([task(1, 60), task(2, 60)], [event(10.25, 12)], "gap"),
    ([task(1, 60)], [], "nothing"),                                         # it has its hour already
    ([task(1, 60), task(2, 60, depends_on=(1,))], [], "nothing")])          # and the other one waits for it
def test_a_high_day_says_why_nothing_was_added(tasks, events, why):
    day = plan("high", tasks, [block(1, 10, 60)], events)
    assert (day.why, day.changes, day.after) == (why, [], 60)


def test_an_added_block_is_as_long_as_the_gap_allows():
    """Half past eleven to quarter past twelve are free, without the breaks before and after."""
    day = plan("high", [task(1, 120)], [block(9, 20, 30)], [event(10.25, 1), event(12.5, 7.25), event(20.75, 1.25)])
    assert [(now.start, now.minutes) for now in new_places(day)] == [(when(11.5), 45)]


def test_the_students_rules_count_on_a_high_day():
    evening = [event(10.25, 8.5)]                                           # free from 7 PM on
    math, history = task(1, 60, course="Math", priority=1), task(2, 60, course="History")
    rules = [binding(RULES["no_late_math"])]
    assert [now.task for now in new_places(plan("high", [math, history], [block(9, 10, 15)], evening, rules))] == [2]
    assert plan("high", [math], [block(9, 10, 15)], evening, rules).why == "gap"
    assert [now.task for now in new_places(plan("high", [math], [block(9, 10, 15)], evening))] == [1]


# --------------------------------------------------------------------------- without any plan
def test_without_a_plan_today_gets_what_rebalance_week_would_put_there():
    tasks = [task(1, 60, due=when(23.9)), task(2, 90, due=when(20, day=1)), task(3, 45, due=when(20, day=4))]
    week = m.optimize(tasks, [], config(profiles=("recommended",))).options[0]["blocks"]
    today = [(b["task_id"], datetime.fromisoformat(b["start"])) for b in week if datetime.fromisoformat(b["start"]) < TONIGHT]
    low, okay, high = (plan(level, tasks) for level in energy.LEVELS)
    assert today and sorted((now.task, now.start) for now in new_places(okay)) == sorted(today)
    assert okay.fresh and all(was is None for was, _now in okay.changes) and okay.after == okay.before
    assert 1 in {now.task for now in new_places(low)} and low.after < low.before
    assert all(now.start < TONIGHT for now in new_places(low))              # what doesn't fit today stays on the list
    assert high.after >= high.before


def test_without_any_task_there_is_nothing_to_do():
    assert plan("okay", []) == energy.Day(0, 0, [], "", True)
    assert plan("low", []).why == "empty" and plan("high", []).why == "nothing"


# --------------------------------------------------------------------------- the plans of the week
def hold(tasks, blocks, events=(), **cfg):
    return energy.hold(tasks, list(events), list(blocks), config(**cfg))


def test_a_plan_of_the_week_leaves_today_alone():
    tasks = [task(1, 120, due=when(20, day=2)), task(2, 60), task(3, 45, depends_on=(2,))]
    rest, events, later, today = hold(tasks, [block(1, 14, 60), block(2, 16, 50), block(3, 9, 45, day=1)])
    assert today == [block(1, 14, 60), block(2, 16, 50)] and later == [block(3, 9, 45, day=1)]
    assert [(t.id, t.remaining_minutes) for t in rest] == [(1, 60), (3, 45)]        # the ten minutes that are left of 2 are no block
    week = m.optimize(rest, events, config()).options[0]
    assert week["blocks"] and all(datetime.fromisoformat(b["start"]) >= TONIGHT for b in week["blocks"]) and not week["unscheduled"]


def test_a_day_without_blocks_stays_empty_too():
    rest, events, _later, today = hold([task(1, 60)], [])
    assert today == [] and [t.id for t in rest] == [1]
    assert all(datetime.fromisoformat(b["start"]) >= TONIGHT for b in m.optimize(rest, events, config()).options[0]["blocks"])


def test_a_block_with_something_new_on_top_of_it_gets_another_place_today():
    rest, _events, _later, today = hold([task(1, 60)], [block(1, 14, 60)], [event(14.5, 1)])
    assert [(b.id, b.minutes) for b in today] == [(100, 60)] and not (today[0].start < when(15.5) and when(14.5) < today[0].end) and not rest
    # A whole day that is taken has no other place: the work goes back to the plan of the week.
    trip = m.CalendarEvent(id=None, start=when(0), end=TONIGHT, is_all_day=True, title="Trip")
    rest, _events, _later, today = hold([task(1, 60)], [block(1, 14, 60)], [trip])
    assert today == [] and [t.remaining_minutes for t in rest] == [60]
    # What takes no time is nothing to run away from.
    for harmless in (event(14.5, 1, transparency="transparent"), event(14.5, 1, calendar_hidden=True), event(14.5, 0)):
        assert hold([task(1, 60)], [block(1, 14, 60)], [harmless])[3] == [block(1, 14, 60)]


def test_what_is_due_today_gets_its_time_all_the_same():
    """Added after the student has picked a low day, say."""
    rest, _events, _later, today = hold([task(1, 60), task(2, 80, due=when(23.9)), task(3, 60, due=when(9, day=1))], [block(1, 14, 60)])
    assert {b.task: sum(x.minutes for x in today if x.task == b.task) for b in today} == {1: 60, 2: 80} and [t.id for t in rest] == [3]


def test_the_block_of_a_finished_task_goes_as_in_every_plan():
    assert hold([task(1, 60)], [block(1, 14, 60), block(7, 16, 30)])[3] == [block(1, 14, 60)]


def test_a_shift_of_todays_blocks_brings_nothing_new():
    tasks, blocks = [task(1, 300), task(2, 45), task(3, 60)], [block(1, 14, 60), block(1, 9, 30, day=1), block(2, 16, 45)]
    assert [(t.id, t.remaining_minutes) for t in energy.only_planned(tasks, [tuple(b[:3]) for b in blocks])] == [(1, 90), (2, 45)]

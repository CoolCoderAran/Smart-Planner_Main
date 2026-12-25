"""Today by energy (backend/energy.py) in awkward weeks: clock changes, days without room, prerequisites, blocks that the student has
put anywhere, rules that contradict each other or break. Whatever the week, for every level:

* only study blocks from now on change, every one of them at most once, and a new place is free, in study hours and not in the past;
* low: the day never gets longer, what is due today keeps its time, nothing gets lost, nothing moves closer than an hour to its
  deadline, behind a task that needs it, or onto a day that is full;
* okay: nothing changes if there is a plan;
* high: everything stays today, and the student's own daily limit holds;
* a plan of the week on such a day puts nothing on today, and today's blocks stay in their places unless something lies on top.
"""
from datetime import timedelta

import pytest

import energy
import mcts_scheduler as m
from support.weeks import random_week

SEEDS = range(240)


def week(seed):
    """A random week with blocks as the calendar has them, all of them ahead."""
    tasks, events, cfg, existing, rules = random_week(seed, iterations=30)
    blocks = [energy.Block(task, start, end, i) for i, (task, start, end) in enumerate(existing, 1) if cfg.now <= start < end]
    return tasks, events, cfg, rules, blocks


def busy(events, now):
    """What nobody can study in: visible events, whole days, and blocks that have begun. (A deadline that ends when it starts takes
    no time.)"""
    out = []
    for e in events:
        if e.calendar_hidden or (e.transparency or "opaque") == "transparent" or e.is_study_block and e.start >= now:
            continue
        out.append((e.start, max(e.end, e.start + timedelta(days=1)) if e.is_all_day else e.end))
    return [(start, end) for start, end in out if start < end]


def overlap(a, b):
    return a[0] < b[1] and b[0] < a[1]


def minutes(blocks, task, until=None):
    return sum(b.minutes for b in blocks if b.task == task and (until is None or b.start < until))


@pytest.mark.parametrize("seed", SEEDS)
def test_the_promises_hold(seed):
    tasks, events, cfg, rules, blocks = week(seed)
    by_id, night, now = {t.id: t for t in tasks}, energy.midnight(cfg.now), cfg.now
    was = {b.id: b for b in blocks}
    for level in energy.LEVELS:
        day = energy.replan(level, tasks, events, blocks, cfg, rules)
        touched = [old for old, _new in day.changes if old]
        assert len(touched) == len(set(touched)) and all(was[b.id] == b and b.task in by_id for b in touched)
        kept = [b for b in blocks if b not in touched]
        fresh = [new for _old, new in day.changes if new]
        final = kept + fresh
        assert day.after == sum(b.minutes for b in final if b.start < night) and day.fresh == (not blocks)
        # A block that only got shorter is where it was. All others have a new place, and it is a good one.
        moved = [(old, new) for old, new in day.changes if new and not (old and old.start == new.start and new.end <= old.end)]
        for old, new in moved:
            span = new.start, new.end
            assert new.start >= now and new.minutes >= energy.LEAST and new.start.weekday() in cfg.work_days
            assert cfg.work_start <= new.start.hour * 60 + new.start.minute and (new.end - timedelta(minutes=1)).date() == new.start.date()
            assert new.end.date() > new.start.date() or new.end.hour * 60 + new.end.minute <= cfg.work_end
            assert not any(overlap(span, taken) for taken in busy(events, now)), (level, new)
            assert not any(overlap(span, other[1:3]) for other in final if other is not new), (level, new)
            assert old is None or old.task == new.task

        if level == "okay" and blocks:
            assert not day.changes
        if level == "low":
            assert day.after <= day.before
            assert all(new.id is not None or new.start < night or not day.fresh for new in fresh)
            for t in tasks:
                if blocks:                                          # (a minute here and there is rounding: blocks last multiples of five)
                    assert -5 < minutes(final, t.id) - minutes(blocks, t.id) < 5 * 4, t
                if t.deadline and now < t.deadline <= night:
                    assert minutes(final, t.id, night) >= minutes(blocks, t.id, night)
            for old, new in moved:
                if new.start >= night:
                    t = by_id[new.task]
                    assert not t.deadline or t.deadline <= now or new.end <= t.deadline - energy.SLACK
                    assert all(new.end <= b.start for b in final if b.task in by_id and t.id in by_id[b.task].depends_on)
                    assert sum(b.minutes for b in final if b.start.date() == new.start.date()) <= cfg.max_daily_minutes
        if level == "high" and blocks:
            begun = sum((e.end - e.start).total_seconds() / 60 for e in events
                        if e.is_study_block and e.start < now and e.start.astimezone(cfg.tz).date() == now.date())
            assert all(b.start >= night for b in touched) and day.after >= day.before
            assert day.after == day.before or day.after + begun <= cfg.max_daily_minutes


@pytest.mark.parametrize("seed", SEEDS)
def test_a_plan_of_the_week_leaves_such_a_day_alone(seed):
    tasks, events, cfg, rules, blocks = week(seed)
    night, taken = energy.midnight(cfg.now), busy(events, cfg.now)
    rest, closed, later, today = energy.hold(tasks, events, blocks, cfg, rules)
    known = {t.id for t in tasks}
    for b in blocks:
        if b.start < night and b.task in known and not any(overlap(b[1:3], x) for x in taken):
            assert b in today
    assert all(b.task in known and b.start < night and not any(overlap(b[1:3], x) for x in taken) for b in today)
    assert later == [b for b in blocks if b.start >= night]
    plan = m.optimize(rest, closed, cfg, existing_blocks=[b[:3] for b in later], rules=rules).options[0]
    assert all(b["start"][:10] > cfg.now.date().isoformat() for b in plan["blocks"])
    # Nobody has to do the same work twice.
    for t in tasks:
        placed = minutes(today, t.id) + sum(b["minutes"] for b in plan["blocks"] if b["task_id"] == t.id)
        assert placed <= max(t.remaining_minutes, minutes(today, t.id)) + energy.LEAST

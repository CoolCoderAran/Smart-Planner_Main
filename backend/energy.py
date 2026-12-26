"""Today by energy: what a low, an okay or a high day does to the study blocks that are still ahead today.

    replan(level, tasks, events, blocks, cfg, rules)    -> Day: which blocks change, or why none do
    hold(tasks, events, blocks, cfg, rules)             -> what is left to plan for a week with such a day in it
    only_planned(tasks, blocks)                         -> the work that has a place already, and nothing else

* Low: about half of the study time stays, first of all what is due today. The heaviest of the rest moves to the next days, never
  closer than an hour to its deadline and never behind a task that needs it. Long blocks that stay become short ones with breaks
  in between. Half an hour of study is no more than a low day can take, so it stays.
* Okay: the day stays as it is planned. Without any plan, it gets what Rebalance week would put there.
* High: everything stays, and the most important open work is added in free gaps: half as much again, at least an hour, within
  the student's own daily limit. What is pulled into today is taken off the later blocks of the task.

The scheduler (mcts_scheduler, or the Go sidecar) knows nothing about energy. It is asked for the best place for one piece of
work at a time, so the calendar, study hours, focus hours and the student's rules count as in every other plan. (A rule that
counts the events of a day counts the study blocks on it, too.)

Pure functions (no Flask, no database), unit-tested in tests/unit/test_energy.py. energy_api.py saves what comes out.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import NamedTuple, Optional

import mcts_scheduler as mcts
import pace

LEVELS = ("low", "okay", "high")
DAYS = 7                    # today and the next days that a low day may move things to: the week on the dashboard
SHORT = 30                  # minutes. No block up to this length is cut,
PIECE = 25                  # and a longer one becomes blocks of about this length.
LEAST = mcts.MIN_CHUNK      # nothing shorter is worth a block
SPARE = 10                  # this much more than half is still "about half", and less than this is no reason for a block
STRETCH = 90                # by how much a block that is cut may end later than before
SLACK = timedelta(hours=1)  # before the deadline of what moves to another day
HOUR = 60
MOST_ADDED, MOST_TRIED = 3, 8       # tasks on a high day
SEARCH = {"profiles": ("recommended",), "iterations": 60, "time_budget_ms": 150}        # one piece has few places to go


class Block(NamedTuple):
    """A study block, with local times."""
    task: int
    start: datetime
    end: datetime
    id: Optional[int] = None        # of the event that it is on the calendar; None: it isn't there yet

    @property
    def minutes(self):
        return int((self.end - self.start).total_seconds() // 60)


@dataclass
class Day:
    before: int = 0                 # minutes of study ahead today
    after: int = 0
    changes: list = field(default_factory=list)     # (how a block was, how it is now); None: it is new, or it goes
    why: str = ""                   # why nothing moved or was added: a key of energy_api.REASONS
    fresh: bool = False             # there was no plan at all


def midnight(now):
    """When today is over for the student."""
    return now.replace(hour=0, minute=0, second=0, microsecond=0, fold=0) + timedelta(days=1)


def total(blocks):
    return sum(b.minutes for b in blocks)


class _Plan:
    """The study blocks from now on, while they are being changed."""

    def __init__(self, tasks, events, blocks, cfg, rules, usual=None):
        self.tasks, self.cfg, self.rules = {t.id: t for t in tasks}, cfg, rules
        self.usual_minutes, self.night = usual, midnight(cfg.now)
        self.events = [e for e in events if not e.is_study_block or e.start < cfg.now]
        self.was, self.blocks = list(blocks), list(blocks)

    def today(self):
        return sorted((b for b in self.blocks if b.start < self.night), key=lambda b: b.start)

    def due_today(self, task):
        return task.deadline is not None and self.cfg.now < task.deadline <= self.night

    def given(self):
        """``{task: minutes that it has today}``"""
        minutes = {}
        for b in self.today():
            minutes[b.task] = minutes.get(b.task, 0) + b.minutes
        return minutes

    def changes(self):
        was, now = {b.id: b for b in self.was}, {b.id: b for b in self.blocks if b.id is not None}
        return [(b, now.get(i)) for i, b in was.items() if now.get(i) != b] + [(None, b) for b in self.blocks if b.id is None]

    # ------------------------------------------------------------------ places
    def find(self, task, minutes, closed=(), **how):
        """The best place for some minutes of work on a task beside the blocks there are: its blocks, or None if there isn't
        room for all of it, or not in time."""
        taken = [mcts.CalendarEvent(id=None, start=b.start, end=b.end, title="Study block") for b in self.blocks]
        cfg = replace(self.cfg, **{**SEARCH, "block_minutes": minutes, "max_daily_minutes": mcts.DAY, **how})
        option = mcts.optimize([replace(task, remaining_minutes=minutes, depends_on=())], self.events + taken + list(closed), cfg,
                               rules=self.rules).options[0]
        found = _blocks(option)
        return found if found and not option["unscheduled"] and self.in_time(task, found[-1].end) else None

    def in_time(self, task, end):
        if task.deadline is not None and self.cfg.now < task.deadline < end:
            return False
        return all(end <= b.start for b in self.blocks if b.task in self.tasks and task.id in self.tasks[b.task].depends_on)

    def later(self, task, minutes):
        """A place on one of the next days that isn't full with it."""
        if task.deadline is not None and task.deadline > self.cfg.now:
            task = replace(task, deadline=task.deadline - SLACK)
        planned = {}
        for b in self.blocks:
            planned[b.start.date()] = planned.get(b.start.date(), 0) + b.minutes
        days = [self.night + timedelta(days=i) for i in range(self.cfg.horizon_days - 1)]
        full = [_closed(day) for day in days if planned.get(day.date(), 0) + minutes > self.cfg.max_daily_minutes]
        if len(full) == len(days):
            return None
        for size in dict.fromkeys((minutes, min(minutes, SHORT))):          # in one piece if there is room for that
            found = self.find(task, minutes, full, block_minutes=size, now=self.night, horizon_days=len(days))
            if found:
                return found
        return None

    # ------------------------------------------------------------------ levels
    def usual(self):
        """There is no plan yet: what Rebalance week would put on today."""
        result, _cfg = pace.plan(list(self.tasks.values()), self.events, replace(self.cfg, profiles=("recommended",)), rules=self.rules,
                                 usual=self.usual_minutes)
        self.blocks = [b for b in _blocks(result.options[0]) if b.start < self.night]

    def okay(self):
        return ""

    def low(self):
        blocks = [b for b in self.today() if b.task in self.tasks]          # (the task of another one is done, or has steps now)
        free = [b for b in blocks if not self.due_today(self.tasks[b.task])]
        base = left = total(self.today())
        wanted, stuck = max(base // 2 + SPARE, SHORT), False
        for b in sorted(free, key=lambda b: (self.tasks[b.task].difficulty, b.minutes, b.start), reverse=True):
            if left <= wanted:
                break
            stays = 0
            if left - b.minutes < base / 4:                     # hardly anything would be left
                if b.minutes < PIECE + LEAST:
                    continue
                stays = PIECE
            new = self.later(self.tasks[b.task], b.minutes - stays) if self.was else []      # without a plan it stays on the list
            if new is None:
                stuck = True
                continue
            self.blocks.remove(b)
            if stays:
                self.blocks.append(b._replace(end=b.start + timedelta(minutes=stays)))
            elif new:
                new[0] = new[0]._replace(id=b.id)
            self.blocks += new
            left -= b.minutes - stays
        for b in [b for b in self.today() if b.task in self.tasks and b.minutes > SHORT]:
            self.cut(b)
        return "empty" if not blocks else "stuck" if stuck else "due" if not free else "light"

    def cut(self, block):
        """Short blocks with breaks in between instead of a long one, from the time it had."""
        self.blocks.remove(block)
        pieces = self.find(replace(self.tasks[block.task], release=block.start), block.minutes, block_minutes=PIECE, horizon_days=1)
        if pieces and len(pieces) > 1 and total(pieces) == block.minutes and pieces[-1].end <= block.end + timedelta(minutes=STRETCH):
            self.blocks += [pieces[0]._replace(id=block.id), *pieces[1:]]
        else:
            self.blocks.append(block)

    def high(self):
        base, given = total(self.today()), self.given()
        begun = total(Block(0, e.start, e.end) for e in self.events
                      if e.is_study_block and e.start.astimezone(self.cfg.tz).date() == self.cfg.now.date())
        room = min(max(HOUR, base // 2), self.cfg.max_daily_minutes - base - begun)
        if room < LEAST:
            return "limit"
        still = {i: (t.remaining_minutes - given.get(i, 0)) // 5 * 5 for i, t in self.tasks.items()}
        wanted = sorted((t for t in self.tasks.values() if still[t.id] >= LEAST and not any(d in self.tasks for d in t.depends_on)),
                        key=lambda t: (not self.due_today(t), t.priority, t.deadline is None, t.deadline or self.night, -t.difficulty))
        added = 0
        for t in wanted[:MOST_TRIED]:
            most = min(still[t.id], room // 5 * 5, HOUR)
            if most < min(still[t.id], SHORT):                  # a quarter of an hour of an essay helps nobody
                continue
            for minutes in dict.fromkeys(n for n in (most, 45, SHORT) if n <= most):
                found = self.find(t, minutes, horizon_days=1)
                if found:
                    self.pull(found[0])
                    room -= minutes
                    added += 1
                    break
            if added == MOST_ADDED or room < LEAST:
                break
        return "" if added else "gap" if wanted else "nothing"

    def pull(self, new):
        """Put a block on today and take its time off the later ones of the task, from the last one on."""
        minutes = new.minutes
        for b in sorted((b for b in self.blocks if b.task == new.task and b.start >= self.night), key=lambda b: b.start, reverse=True):
            if minutes <= 0:
                break
            self.blocks.remove(b)
            if b.minutes - minutes >= SPARE:
                self.blocks.append(b._replace(end=b.start + timedelta(minutes=max(b.minutes - minutes, LEAST))))
            elif new.id is None:
                new = new._replace(id=b.id)
            minutes -= b.minutes
        self.blocks.append(new)


def _blocks(option):
    return [Block(b["task_id"], datetime.fromisoformat(b["start"]), datetime.fromisoformat(b["end"])) for b in option["blocks"]]


def _closed(day):
    """A whole day without room. (As a study block, so that no rule takes it for an event on the calendar.)"""
    return mcts.CalendarEvent(id=None, start=day, end=day + timedelta(days=1), is_all_day=True, is_study_block=True, title="Closed")


def replan(level, tasks, events, blocks, cfg, rules=(), usual=None):
    """Today for a level of energy. ``blocks``: all study blocks from now on. ``usual``: the student's pace, minutes a day."""
    plan = _Plan(tasks, events, blocks, cfg, rules, usual)
    if not blocks:
        plan.usual()
    before = total(plan.today())
    why = getattr(plan, level)()
    return Day(before, total(plan.today()), plan.changes(), why, fresh=not blocks)


def hold(tasks, events, blocks, cfg, rules=()):
    """For a plan of the whole week on a day that follows the student's energy: today stays as it is.

    Returns ``(tasks, events, blocks, today)``: what is left to plan, with today closed, the blocks from tomorrow on, and those of
    today. Two things may still happen there. A block that has something new on the calendar on top of it gets another place, and
    what is due today and has too little time gets some."""
    plan = _Plan(tasks, events, blocks, cfg, rules)
    fixed = [(e.start, e.end) for e in plan.events
             if e.start < e.end and not e.calendar_hidden and (e.transparency or "opaque").lower() != "transparent"]
    for b in plan.today():
        known = plan.tasks.get(b.task)
        if known is None or any(b.start < end and start < b.end for start, end in fixed):
            plan.blocks.remove(b)
            found = known and plan.find(known, b.minutes, horizon_days=1)
            if found:
                plan.blocks.append(found[0]._replace(id=b.id))
    given = plan.given()
    for t in plan.tasks.values():
        short = t.remaining_minutes - given.get(t.id, 0)
        if plan.due_today(t) and short >= LEAST:
            found = plan.find(t, short, block_minutes=cfg.block_minutes, horizon_days=1)
            if found:
                plan.blocks += found
                given[t.id] = t.remaining_minutes
    rest = [replace(t, remaining_minutes=t.remaining_minutes - given.get(t.id, 0)) for t in tasks]
    return ([t for t in rest if t.remaining_minutes >= LEAST], [*events, _closed(plan.night - timedelta(days=1))],
            [b for b in plan.blocks if b.start >= plan.night], plan.today())


def only_planned(tasks, blocks):
    """For a shift of the study blocks there are, ``(task id, start, end)``: nothing else may be pulled into the day with them."""
    minutes = {}
    for task, start, end in blocks:
        minutes[task] = minutes.get(task, 0) + int((end - start).total_seconds() // 60)
    return [replace(t, remaining_minutes=minutes[t.id]) for t in tasks if minutes.get(t.id)]

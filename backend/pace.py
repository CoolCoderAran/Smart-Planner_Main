"""How full the days of a plan get: as full as the student's days usually are.

The daily limit (Scheduling preferences) is what a student is ready for at most, not what they do every day. So a plan
starts from their usual pace, which telemetry_engine learns from five days with focus sessions. Only if a deadline can't be kept
like that do the days get fuller: halfway to the limit first, then up to it.
"""
from __future__ import annotations

from dataclasses import replace

import crisis_recovery
import mcts_scheduler
from timezones import duration

LEAST_DAY = 60          # minutes. Somebody who studied little so far still gets a plan that leads somewhere


def _blocks(minutes, cfg):
    """The same in whole study blocks: half a block at the end of a day would stay empty. Never more than the limit."""
    return min(cfg.max_daily_minutes, -(-minutes // cfg.block_minutes) * cfg.block_minutes)


def usual_day(usual, cfg):
    """Minutes of study on a day as this student's days are. The limit if that isn't known yet."""
    return _blocks(max(usual, LEAST_DAY), cfg) if usual else cfg.max_daily_minutes


def plan(tasks, events, cfg, existing=(), rules=(), usual=None):
    """``(result of the scheduler, the cfg it was made with)``. ``usual``: minutes a day, None if that isn't known yet."""
    first, limit = usual_day(usual, cfg), cfg.max_daily_minutes
    due, best = crisis_recovery.due_in(tasks, cfg), None
    for minutes in dict.fromkeys((first, _blocks((first + limit) // 2, cfg), limit)):
        fuller = replace(cfg, max_daily_minutes=minutes)
        result = mcts_scheduler.optimize(tasks, events, fuller, existing_blocks=existing, rules=rules)
        missed = crisis_recovery.missed_minutes(result.options[0], due)
        if best is None or missed < best[0]:
            best = missed, result, fuller
        if not missed:
            break
    return best[1:]


def words(cfg, used, usual):
    """One sentence about it for the student, or "" if there is nothing to say yet. ``used``: the cfg that :func:`plan` returned."""
    if not usual:
        return ""
    first, most = usual_day(usual, cfg), used.max_daily_minutes
    if most <= first:
        return f"Your days stay about as full as usual: up to {duration(most)} of study."
    return f"Up to {duration(most)} of study a day. With {duration(first)}, about your usual pace, more work would miss its deadline."

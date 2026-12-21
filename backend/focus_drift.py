"""Focus Mode drift detection + "shift the rest of today" (Execution Cockpit).

Pure functions (no Flask, no database), unit-tested in tests/test_focus_cockpit.py:

* :func:`detect` decides whether a running session has drifted. It drifts when it runs
  ``DRIFT_MINUTES`` (15) past its scheduled MCTS slot, past its planned end when it has no
  slot, or when the student extends it. If so, it finds the first thing today that the
  overrun now collides with: a study block (movable) or a calendar event (fixed).
* :func:`plan_shift` builds the non-destructive fix: a Minimal Churn MCTS run (the same
  optimizer profile Rescue My Week uses) with the rest of the focus session treated as busy
  time, the focus task's remaining work reduced by the time being spent on it now, and the
  student's active Lisp rules applied. It returns an optimizer option. Nothing is written
  here: the route applies it through ``rebalance.apply_option``, which goes through the
  conflict-checked revision log, so Undo works like any other rebalance.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Optional, Sequence

import mcts_scheduler as mcts

DRIFT_MINUTES = 15
SHIFT_ITERATIONS = 400
SHIFT_BUDGET_MS = 600
FOCUS_BUSY_ID = -900_001


@dataclass(frozen=True)
class Upcoming:
    """Something later today the overrun can collide with."""
    title: str
    start: datetime
    end: datetime
    kind: str                     # "block" (Syllabix study block, movable) | "event" (calendar, fixed)
    task_id: Optional[int] = None


def _clock(dt):
    return dt.strftime("%I:%M %p").lstrip("0")


def detect(now, projected_end, upcoming: Sequence[Upcoming], *, slot=None, planned_end=None,
           extended=False, focus_task_id=None, tz=timezone.utc):
    """Has the session drifted, and into what?

    ``slot``: ``(start, end)`` of the MCTS study block this session belongs to, or None.
    ``planned_end``: when the session's own timer ends (paused time added). ``projected_end``:
    when the student will actually stop (at least ``now``; once drift triggers, at least
    ``DRIFT_MINUTES`` from now, since they are still working). Returns a JSON-ready dict.
    """
    projected_end = max(projected_end, now)
    anchor = slot[1] if slot else planned_end
    overrun = max(0, int((now - anchor).total_seconds() // 60)) if anchor else 0
    late = anchor is not None and now - anchor >= timedelta(minutes=DRIFT_MINUTES)
    triggered = bool(extended or late)
    if triggered:     # still going past the slot: assume at least one more check interval of work
        projected_end = max(projected_end, now + timedelta(minutes=DRIFT_MINUTES))
    today = now.astimezone(tz).date()
    later = sorted((u for u in upcoming
                    if u.end > now and u.start.astimezone(tz).date() == today
                    and not (u.kind == "block" and focus_task_id is not None and u.task_id == focus_task_id)),
                   key=lambda u: (u.start, u.title))
    conflict = next((u for u in later if u.start < projected_end), None)
    movable_today = [u for u in later if u.kind == "block"]
    out = {
        "drift": False, "triggered": triggered, "reason": "extended" if extended else ("overrun" if late else None),
        "overrun_minutes": overrun, "projected_end": projected_end.isoformat(),
        "slot_end": slot[1].isoformat() if slot else None, "conflict": None,
        "can_shift": False, "movable_blocks_today": len(movable_today), "message": None,
    }
    if not triggered or conflict is None:
        return out
    when = _clock(conflict.start.astimezone(tz))
    out["conflict"] = {"title": conflict.title, "start": conflict.start.isoformat(), "kind": conflict.kind,
                       "task_id": conflict.task_id, "label": f"{when} {conflict.title}"}
    out["drift"] = True
    out["can_shift"] = bool(movable_today)
    if conflict.kind == "block":
        out["message"] = f"Overruns your {when} {conflict.title}. Shift the rest of today?"
    elif movable_today:
        out["message"] = f"Runs into {conflict.title} at {when}. Shift the rest of today's study blocks?"
    else:
        out["message"] = f"Runs into {conflict.title} at {when}."
    return out


def plan_shift(tasks, events, existing, cfg, *, busy_until, focus_task_id=None, session_minutes=0, rules=()):
    """Minimal-churn re-plan around the running session. Returns
    ``{"option", "moved", "kept", "warnings", "symbolic"}``; ``option`` is ready for
    ``rebalance.apply_option``. Never places a block before ``busy_until``."""
    busy_until = max(busy_until, cfg.now)
    focus = mcts.CalendarEvent(id=FOCUS_BUSY_ID, start=cfg.now, end=busy_until, title="Focus session")
    adjusted = []
    for t in tasks:
        if focus_task_id is not None and t.id == focus_task_id and session_minutes:
            t = replace(t, remaining_minutes=max(15, t.remaining_minutes - int(session_minutes)))
        adjusted.append(t)
    run_cfg = replace(cfg, profiles=("rescue_minimal_churn",), churn_horizon_hours=cfg.horizon_days * 24,
                      iterations=SHIFT_ITERATIONS, time_budget_ms=SHIFT_BUDGET_MS, priority_first=False)
    result = mcts.optimize(adjusted, list(events) + [focus], run_cfg, existing_blocks=existing, rules=rules)
    option = dict(result.options[0], label="Focus overrun shift")
    planned = {(b["task_id"], b["start_utc"]) for b in option["blocks"]}
    titles = {t.id: t.title for t in adjusted}
    moved, kept = [], 0
    for tid, s, e in existing:
        key = (tid, s.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"))
        if key in planned:
            kept += 1
        else:
            to = next((b for b in option["blocks"] if b["task_id"] == tid and b["start_utc"] > key[1]), None)
            moved.append({"task_id": tid, "title": titles.get(tid, "Study block"), "from": s.isoformat(),
                          "to": to["start"] if to else None})
    return {"option": option, "moved": moved, "kept": kept, "warnings": result.warnings,
            "symbolic": result.symbolic}

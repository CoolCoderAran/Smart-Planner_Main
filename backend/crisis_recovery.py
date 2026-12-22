"""Predictive risk engine + "Rescue My Week" (Cognitive Engine v3).

Forecast (deterministic, ~ms): built on the optimizer's own model (``mcts_scheduler.build_problem``:
free time after calendar events and buffers, working hours, daily cap, calibrated chunks,
prerequisites), so the risk view and the schedule never disagree.

* **Deadline breach probability.** Prerequisites inherit their dependents' deadlines
  (``eff_deadline(p) = min(own, eff_deadline(d) - work(d))``). For a deadline D the demand S is
  all work whose effective deadline is <= D; the capacity K is the schedulable time between now
  and D. Real work is ``S * exp(e)``, ``e ~ N(-s^2/2, s^2)`` (mean-preserving lognormal) with
  ``s = cv * sqrt((1 + rho (n - 1)) / n)``: per-task estimate noise ``cv`` from telemetry,
  partially correlated (``rho = 0.5``) because one student's estimates err together. So
  ``P(breach) = 1 - Phi((ln(K/S) + s^2/2) / s)``, floored at 0.5 when an earliest-deadline-first
  simulation already finishes late.
* **Cognitive load / burnout spikes.** Days whose planned study minutes exceed
  ``SPIKE_FACTOR`` (1.3) x the student's sustainable daily focus (telemetry_engine), plus the
  minimum daily pace the deadlines require even with perfect spreading.
* **DAG bottlenecks.** Slip a prerequisite by one day: every downstream task with a deadline and
  less than a day of slack (or no room at all) breaks. Two or more = an alert.

Rescue: three plans from the same optimizer, side by side, with Pareto flags over
(missed deadline minutes, moved blocks, peak daily load):

1. **Minimal Churn**: keeps existing blocks, weights churn heavily, shifts only what breaks.
2. **Protected Sleep & Buffer**: daily cap = sustainable load, +10 min buffers; P3 / undated
   work that no longer fits is flagged to defer.
3. **Sprint Mode**: P1 before deadline order, soft Lisp rules relaxed (listed as overridden);
   hard rules always hold.

Plans only ever touch Syllabix study blocks (calendar events are inputs, never moved) and are
applied through ``rebalance.apply_option`` -> the conflict-checked revision log, so Undo works.
"""
from __future__ import annotations

import hashlib
import json
import math
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import engine_client
import mcts_scheduler as mcts

RHO = 0.5
SPIKE_FACTOR = 1.3
SLIP_MINUTES = 1440
HIGH, MEDIUM = 0.6, 0.3
RESCUE_ITERATIONS = 400
RESCUE_BUDGET_MS = 900


def _phi(z):
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def breach_probability(demand, capacity, cv, n=1):
    """P(real work > capacity) under the mean-preserving lognormal model."""
    if demand <= 0:
        return 0.0
    if capacity <= 0:
        return 1.0
    n = max(1, n)
    s = max(0.05, cv) * math.sqrt((1.0 + RHO * (n - 1)) / n)
    return round(1.0 - _phi((math.log(capacity / demand) + s * s / 2.0) / s), 4)


def _level(p):
    return "high" if p >= HIGH else "medium" if p >= MEDIUM else "low"


def _iso(abs_min, cfg, day0):
    return mcts._abs_to_dt(abs_min, cfg, day0).isoformat()


def forecast(tasks, events, cfg, sustainable_minutes=None, planned_by_day=None):
    """Risk payload for the next ``cfg.horizon_days``. ``planned_by_day``: {iso date: study minutes
    already scheduled}; without it, the simulation's own placement is used as the load."""
    problem, day0, now_abs, warnings = mcts.build_problem(tasks, events, cfg)
    T = problem.tasks
    H = cfg.horizon_days
    DAY = mcts.DAY
    sim = mcts._greedy(problem, "earliest")
    finish, placed = {}, {}
    for tid, _i, s, e in sim.placements:
        finish[tid] = max(finish.get(tid, e), e)
        placed[tid] = placed.get(tid, 0) + (e - s)
    work = {tid: sum(t.chunks) for tid, t in T.items()}

    cap_day = [min(cfg.max_daily_minutes, sum(b - a for a, b in problem.initial_free[d])) for d in range(H)]

    def capacity_until(t_abs):
        total = 0
        for d in range(H):
            if (d + 1) * DAY <= t_abs:
                total += cap_day[d]
            elif d * DAY < t_abs:
                part = sum(max(0, min(b, t_abs) - a) for a, b in problem.initial_free[d])
                total += min(cap_day[d], part)
        return total

    # effective deadlines (prerequisites inherit their dependents' deadlines)
    dependents = {tid: [] for tid in T}
    for t in T.values():
        for dep in t.deps:
            dependents[dep].append(t.id)
    eff = {}

    def eff_deadline(tid, seen=()):
        if tid in eff:
            return eff[tid]
        best = T[tid].deadline
        for d in dependents[tid]:
            if d in seen:
                continue
            dd = eff_deadline(d, seen + (tid,))
            if dd is not None:
                cand = dd - work[d]
                best = cand if best is None else min(best, cand)
        eff[tid] = best
        return best

    for tid in T:
        eff_deadline(tid)

    horizon_end = H * DAY
    deadlines = []
    dated = sorted((tid for tid in T if eff[tid] is not None), key=lambda t: (eff[t], t))
    for tid in T:
        t = T[tid]
        if t.deadline is None or t.deadline > horizon_end or tid < 0:
            continue
        group = [x for x in dated if eff[x] <= t.deadline]
        demand = sum(work[x] for x in group)
        capacity = capacity_until(t.deadline)
        p = breach_probability(demand, capacity, cfg.velocity_cv, len(group))
        late = tid not in finish or placed.get(tid, 0) < work[tid] or finish[tid] > t.deadline
        if late:
            p = max(p, 0.5)
        deadlines.append({
            "task_id": tid, "title": t.title, "priority": t.priority, "due": _iso(t.deadline, cfg, day0),
            "probability": round(p, 3), "level": _level(p),
            "projected_finish": _iso(finish[tid], cfg, day0) if tid in finish else None,
            "slack_hours": round((t.deadline - finish[tid]) / 60, 1) if tid in finish else None,
            "demand_minutes": demand, "capacity_minutes": capacity, "competing_tasks": len(group),
        })
    deadlines.sort(key=lambda x: (-x["probability"], x["due"]))

    sustainable = sustainable_minutes or int(round(0.75 * cfg.max_daily_minutes))
    sim_by_day = {}
    for _tid, _i, s, e in sim.placements:
        sim_by_day[s // DAY] = sim_by_day.get(s // DAY, 0) + (e - s)
    load = []
    for d in range(H):
        iso = (day0 + timedelta(days=d)).isoformat()
        planned = (planned_by_day or {}).get(iso, 0) if planned_by_day is not None else sim_by_day.get(d, 0)
        ratio = planned / sustainable if sustainable else 0.0
        load.append({"date": iso, "planned_minutes": int(planned), "sustainable_minutes": sustainable,
                     "ratio": round(ratio, 2), "spike": ratio > SPIKE_FACTOR, "capacity_minutes": cap_day[d]})

    pace, pace_task = 0.0, None
    for x in deadlines:
        t = T[x["task_id"]]
        days = sum(1 for d in range(min(H, t.deadline // DAY + 1)) if cap_day[d] > 0 and (d + 1) * DAY > now_abs)
        need = x["demand_minutes"] / max(1, days)
        if need > pace:
            pace, pace_task = need, x["title"]

    slack = {tid: (T[tid].deadline - finish[tid]) if (tid in finish and T[tid].deadline is not None
                                                      and placed.get(tid, 0) >= work[tid]) else None for tid in T}

    def descendants(tid):
        out, stack = [], list(dependents[tid])
        while stack:
            d = stack.pop()
            if d not in out:
                out.append(d)
                stack.extend(dependents[d])
        return out

    bottlenecks = []
    for tid in T:
        if not dependents[tid] or tid < 0:
            continue
        broken = [d for d in descendants(tid) if T[d].deadline is not None and T[d].deadline <= horizon_end
                  and (slack[d] is None or slack[d] < SLIP_MINUTES)]
        if broken:
            bottlenecks.append({
                "task_id": tid, "title": T[tid].title, "severity": "alert" if len(broken) >= 2 else "watch",
                "cascades_to": [{"task_id": d, "title": T[d].title, "due": _iso(T[d].deadline, cfg, day0),
                                 "slack_hours": None if slack[d] is None else round(slack[d] / 60, 1)} for d in broken],
                "message": f"If “{T[tid].title}” slips a day, {len(broken)} deadline"
                           f"{'s' if len(broken) != 1 else ''} break: " + ", ".join(T[d].title for d in broken[:3]),
            })
    bottlenecks.sort(key=lambda b: (b["severity"] != "alert", -len(b["cascades_to"]), b["title"]))

    at_risk = [x for x in deadlines if x["level"] != "low"]
    spikes = [x for x in load if x["spike"]]
    headline = ("On track: no deadline is at risk in the next %d days." % H) if not at_risk and not spikes else \
        "; ".join(filter(None, [
            f"{len(at_risk)} deadline{'s' if len(at_risk) != 1 else ''} at risk" if at_risk else None,
            f"{len(spikes)} overloaded day{'s' if len(spikes) != 1 else ''}" if spikes else None,
            f"{sum(1 for b in bottlenecks if b['severity'] == 'alert')} bottleneck"
            if any(b["severity"] == "alert" for b in bottlenecks) else None]))
    return {
        "horizon_days": H,
        "sustainable_daily_minutes": sustainable,
        "deadlines": deadlines,
        "load": load,
        "required_daily_pace": {"minutes": int(round(pace)), "driver": pace_task,
                                "alert": pace > SPIKE_FACTOR * sustainable},
        "bottlenecks": bottlenecks,
        "summary": {"at_risk": len(at_risk), "high": sum(1 for x in at_risk if x["level"] == "high"),
                    "max_probability": max((x["probability"] for x in deadlines), default=0.0),
                    "spike_days": len(spikes), "bottlenecks": sum(1 for b in bottlenecks if b["severity"] == "alert"),
                    "rescue_recommended": bool(at_risk or spikes), "headline": headline},
        "warnings": warnings,
    }


def compact(payload, limit=3):
    """Small payload for the Dashboard panel."""
    return {"summary": payload["summary"], "top_risks": payload["deadlines"][:limit],
            "next_spike": next((x for x in payload["load"] if x["spike"]), None),
            "top_bottleneck": next(iter(payload["bottlenecks"]), None),
            "required_daily_pace": payload["required_daily_pace"]}


def fingerprint(tasks, events, existing, cfg, sustainable):
    """Changes whenever a task, event, study block or preference changes (or the hour turns)."""
    data = [
        [(t.id, t.remaining_minutes, str(t.deadline), t.priority, t.depends_on, str(t.release)) for t in tasks],
        sorted((str(e.start), str(e.end), e.is_all_day, e.transparency, e.calendar_hidden, e.is_study_block)
               for e in events),
        sorted((tid, str(s), str(e)) for tid, s, e in existing),
        [cfg.horizon_days, cfg.work_start, cfg.work_end, cfg.max_daily_minutes, cfg.buffer_minutes, list(cfg.work_days),
         cfg.velocity_cv, cfg.now.astimezone(timezone.utc).strftime("%Y-%m-%d %H")],
        sustainable,
    ]
    return hashlib.sha256(json.dumps(data, default=str).encode()).hexdigest()[:40]


# ---------------------------------------------------------------------------
# Rescue My Week
# ---------------------------------------------------------------------------

def _plan_metrics(option, existing, tasks_by_id):
    keep = {(b["task_id"], b["start_utc"]) for b in option["blocks"]}
    moved = sum(1 for tid, s, _e in existing
                if (tid, s.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")) not in keep)
    late_minutes = sum(b["minutes"] for b in option["blocks"] if b["late"])
    missing = sum(u["minutes"] for u in option["unscheduled"])
    broken = {b["task_id"] for b in option["blocks"] if b["late"]} | {u["task_id"] for u in option["unscheduled"]}
    p1_broken = [tid for tid in broken if tasks_by_id.get(tid) and tasks_by_id[tid].priority == 1]
    return {"missed_minutes": late_minutes + missing, "deadlines_missed": len(broken), "p1_missed": len(p1_broken),
            "moved_blocks": moved, "peak_daily_minutes": max((d["scheduled_minutes"] for d in option["day_metrics"]), default=0),
            "blocks": len(option["blocks"])}


def _pareto(plans):
    keys = ("missed_minutes", "moved_blocks", "peak_daily_minutes")
    for p in plans:
        m = p["metrics"]
        p["pareto_optimal"] = not any(
            all(q["metrics"][k] <= m[k] for k in keys) and any(q["metrics"][k] < m[k] for k in keys)
            for q in plans if q is not p)
    return plans


def propose(tasks, events, cfg, existing=(), rules=(), sustainable_minutes=None):
    """Three Rescue plans (dicts with ``option`` = an optimizer option ready for apply)."""
    base = replace(cfg, iterations=RESCUE_ITERATIONS, time_budget_ms=RESCUE_BUDGET_MS, priority_first=False)
    by_id = {t.id: t for t in tasks}
    soft = [b for b in rules if b.kind == "soft"]
    hard = [b for b in rules if b.kind == "hard"]
    sustainable = sustainable_minutes or int(round(0.75 * cfg.max_daily_minutes))
    cap = max(60, min(cfg.max_daily_minutes, sustainable))
    runs = [
        ("minimal_churn", replace(base, profiles=("rescue_minimal_churn",), churn_horizon_hours=cfg.horizon_days * 24),
         list(rules), [],
         "Keeps your existing blocks; only what no longer fits moves."),
        ("protected", replace(base, profiles=("rescue_protected",), max_daily_minutes=cap,
                              buffer_minutes=min(45, cfg.buffer_minutes + 10)), list(rules), [],
         f"At most {cap} min of study a day with {min(45, cfg.buffer_minutes + 10)}-min breaks."),
        ("sprint", replace(base, profiles=("rescue_sprint",), priority_first=True), hard, [b.name for b in soft],
         "P1 work first; soft rules are relaxed until the crunch is over."),
    ]
    solutions = {}
    if engine_client.enabled():
        problem, day0, _now, _warnings = mcts.build_problem(tasks, events, base, rules)
        blocks = [(tid, mcts._to_abs(s, cfg, day0), mcts._to_abs(e, cfg, day0)) for tid, s, e in existing]
        solutions = engine_client.rescue(problem, blocks, sustainable) or {}
    plans = []
    for key, run_cfg, run_rules, overridden, note in runs:
        result = mcts.optimize(tasks, events, run_cfg, existing_blocks=existing, rules=run_rules, solution=solutions.get(key))
        option = result.options[0]
        meta = mcts.profile_meta(run_cfg.profiles[0])
        plan = {"key": key, "label": meta["label"], "description": meta["description"], "note": note,
                "option": option, "metrics": _plan_metrics(option, existing, by_id),
                "overridden_rules": overridden, "warnings": result.warnings, "deferred": []}
        if key == "protected":
            plan["deferred"] = [
                {"task_id": u["task_id"], "title": u["title"], "minutes": u["minutes"]}
                for u in option["unscheduled"]
                if by_id.get(u["task_id"]) and (by_id[u["task_id"]].priority >= 3 or by_id[u["task_id"]].deadline is None)
            ]
        plans.append(plan)
    return _pareto(plans)


def validate_plan(option, tasks, events, cfg):
    """Invariant checks used by tests and before apply: prerequisites respected, no overlap with
    busy calendar time, nothing in the past. Returns a list of problems (empty = valid)."""
    problems = []
    blocks = sorted(option["blocks"], key=lambda b: b["start"])
    ends, starts = {}, {}
    for b in blocks:
        s, e = datetime.fromisoformat(b["start"]), datetime.fromisoformat(b["end"])
        starts.setdefault(b["task_id"], s)
        ends[b["task_id"]] = max(ends.get(b["task_id"], e), e)
        if s < cfg.now:
            problems.append(f"{b['title']} starts in the past")
    by_id = {t.id: t for t in tasks}
    for tid, s in starts.items():
        for dep in (by_id[tid].depends_on if tid in by_id else ()):
            if dep in ends and ends[dep] > s:
                problems.append(f"{by_id[tid].title} starts before its prerequisite finishes")
    for b in blocks:
        s, e = datetime.fromisoformat(b["start"]), datetime.fromisoformat(b["end"])
        for ev in events:
            if ev.calendar_hidden or ev.is_study_block or (ev.transparency or "opaque") == "transparent" or ev.is_all_day:
                continue
            if max(s, ev.start) < min(e, ev.end):
                problems.append(f"{b['title']} overlaps the calendar event {ev.title or ev.id}")
    return problems

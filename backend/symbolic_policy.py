"""Bridge between compiled Lisp rules (lisp_engine) and the MCTS scheduler.

Three hooks, all called from mcts_scheduler:

* :meth:`SymbolicPolicy.allows` - hard-constraint pruning. Every candidate ``(task, start)``
  the scheduler considers (greedy seeds, MCTS expansion, rollouts, kept blocks) must pass
  every active ``:hard`` rule, so a returned plan can't contain a forbidden placement.
* :meth:`SymbolicPolicy.soft_total` - the rollout reward's ``rules`` component: the sum of
  ``:soft`` rule deltas over a complete schedule.
* :meth:`SymbolicPolicy.best_slot` - the ``rules`` placement strategy: the slot with the best
  soft score, so soft preferences can actually move blocks (the other strategies only ever
  pick the earliest / peak / least-loaded slot).

Rule results are memoised per optimisation run. The key holds only what a rule can observe:
``(rule, task, start, end)`` plus the day load and/or previous task when the rule declared the
``state`` / ``prev-task`` parameters. A rule that errors (budget, type error...) is switched
off for the rest of the run and reported as a warning instead of failing the rebalance. So is a
rule that is merely slow: each evaluation is bounded, but a plan asks for tens of thousands.
"""
import math
from datetime import timedelta
from operator import itemgetter
from time import thread_time

from lisp_engine import BACK_TO_BACK_MINUTES, EvalTimeout, LispError, Now, Prefs, Slot, State, UserProfile
from lisp_engine import Event as RuleEvent
from lisp_engine import Task as RuleTask

DAY = 1440
CACHE_LIMIT = 250_000
SOFT_SCALE = 25.0          # average per-block delta that moves the rules score ~3/4 of the way
MAX_SCAN = 1500            # candidate starts examined by the ``rules`` strategy per placement
MIN_RUN_SECONDS = 2.0      # processor time of a run (or 3x its time budget) before slow rules are dropped: waiting isn't their fault
_start = itemgetter(2)


class SymbolicPolicy:
    def __init__(self, bindings, *, cfg, day0, now_abs, tasks, events_by_day):
        ordered = sorted(bindings, key=lambda b: (-b.priority, b.name))
        self.hard = [b for b in ordered if b.kind == "hard"]
        self.soft = [b for b in ordered if b.kind == "soft"]
        self.by_name = {b.name: b for b in ordered}
        self.hard_prev = any(b.rule.uses_prev for b in self.hard)
        self.soft_prev = any(b.rule.uses_prev for b in self.soft)
        self.cfg = cfg
        self.weekday0 = day0.weekday()
        self.dates = [(day0 + timedelta(days=d)).isoformat() for d in range(cfg.horizon_days + 2)]
        self.tasks = {
            tid: RuleTask(tid, t.title, t.course, t.priority, t.difficulty, sum(t.chunks), t.deadline, t.deps,
                          estimate=t.estimate)
            for tid, t in tasks.items()
        }
        self.state = State(events_by_day)
        self.prefs = Prefs(cfg.work_start, cfg.work_end, cfg.peak_start, cfg.peak_end,
                           cfg.max_daily_minutes, cfg.block_minutes)
        self.now = Now(now_abs)
        self.profile = cfg.user_profile if isinstance(cfg.user_profile, UserProfile) else UserProfile()
        self.window = cfg.buffer_minutes + BACK_TO_BACK_MINUTES
        self.hard_cache = {}
        self.soft_cache = {}
        self.disabled = {}           # rule name -> error message
        self.pruned = {}             # (rule name, task id) -> [distinct candidates pruned, sample]
        self.evaluations = 0
        self.spent = {}              # rule name -> seconds
        self.deadline = thread_time() + max(MIN_RUN_SECONDS, 3 * cfg.time_budget_ms / 1000)

    # -- inputs ---------------------------------------------------------------
    def _values(self, tid, start, end, load, prev_tid):
        day = start // DAY
        slot = Slot(start, end, (self.weekday0 + day) % 7, load,
                    self.dates[day] if 0 <= day < len(self.dates) else "")
        prev = self.tasks.get(prev_tid) if prev_tid is not None else None
        return (self.tasks[tid], slot, self.state, prev, self.prefs, self.now, self.profile)

    def _prev_in(self, placements, start):
        """Task of the block that ends within the back-to-back window before ``start``."""
        lo, best, best_end = start - self.window, None, -1
        for tid, _i, s, e in placements:
            if lo <= e <= start and e > best_end:
                best, best_end = tid, e
        return best

    def _disable(self, binding, exc):
        self.disabled.setdefault(binding.name, f"{type(exc).__name__}: {exc}")

    def _evaluate(self, binding, values):
        """The rule's verdict (hard) or score (soft); None once the rule had to be switched off."""
        self.evaluations += 1
        started = thread_time()
        try:
            result = binding.rule.allows(values) if binding.kind == "hard" else binding.rule.score(values)
        except LispError as exc:
            self._disable(binding, exc)
            return None
        now = thread_time()
        self.spent[binding.name] = self.spent.get(binding.name, 0.0) + now - started
        if now > self.deadline:
            slow = max(self.spent.values()) / 4
            for name in [name for name, spent in self.spent.items() if spent >= slow]:
                self._disable(self.by_name[name], EvalTimeout("rule is too slow to check for every possible time"))
            self.spent.clear()
            self.deadline = now + MIN_RUN_SECONDS / 4
        return result

    def _trim(self, cache):
        if len(cache) > CACHE_LIMIT:
            cache.clear()

    # -- hard rules -----------------------------------------------------------
    def allows(self, state, tid, start, end):
        if not self.hard:
            return True
        load = state.load[start // DAY]
        prev = self._prev_in(state.placements, start) if self.hard_prev else None
        return self._allows(tid, start, end, load, prev)

    def _allows(self, tid, start, end, load, prev):
        cache = self.hard_cache
        values = None
        for i, b in enumerate(self.hard):
            if b.name in self.disabled:
                continue
            r = b.rule
            key = (i, tid, start, end, load if r.uses_state else None, prev if r.uses_prev else None)
            ok = cache.get(key)
            if ok is None:
                if values is None:
                    values = self._values(tid, start, end, load, prev)
                ok = self._evaluate(b, values)
                if ok is None:
                    continue
                self._trim(cache)
                cache[key] = ok
                if not ok:
                    entry = self.pruned.get((b.name, tid))
                    if entry is None:
                        self.pruned[(b.name, tid)] = [1, (tid, start, end, load, prev)]
                    else:
                        entry[0] += 1
            if not ok:
                return False
        return True

    # -- soft rules -----------------------------------------------------------
    def _soft(self, tid, start, end, load, prev):
        cache = self.soft_cache
        values = None
        total = 0.0
        for i, b in enumerate(self.soft):
            if b.name in self.disabled:
                continue
            r = b.rule
            key = (i, tid, start, end, load if r.uses_state else None, prev if r.uses_prev else None)
            d = cache.get(key)
            if d is None:
                if values is None:
                    values = self._values(tid, start, end, load, prev)
                d = self._evaluate(b, values)
                if d is None:
                    continue
                self._trim(cache)
                cache[key] = d
            total += d
        return total

    def _walk(self, state):
        """Yield ``(tid, start, end, load_of_others, prev_tid)`` for each placed block."""
        ordered = sorted(state.placements, key=_start)
        prev_tid, prev_end = None, None
        for tid, _i, s, e in ordered:
            prev = prev_tid if (self.soft_prev and prev_end is not None and s - self.window <= prev_end <= s) else None
            yield tid, s, e, state.load[s // DAY] - (e - s), prev
            prev_tid, prev_end = tid, e

    def soft_total(self, state):
        return sum((self._soft(tid, s, e, load, prev) for tid, s, e, load, prev in self._walk(state)), 0.0)

    def rules_component(self, state):
        """Map the soft total to [0, 1] for the reward (0.5 = neutral)."""
        n = len(state.placements)
        if not n:
            return 0.5
        return 0.5 + 0.5 * round(math.tanh(self.soft_total(state) / n / SOFT_SCALE), 9)

    def candidate_score(self, state, tid, start, end):
        load = state.load[start // DAY]
        prev = self._prev_in(state.placements, start) if self.soft_prev else None
        return self._soft(tid, start, end, load, prev)

    def best_slot(self, state, tid, length, ready, first_day, last_day, deadline):
        """The ``rules`` strategy: highest soft score (ties -> earliest) among allowed slots."""
        cfg = self.cfg
        best = None
        scanned = 0
        for day in range(first_day, last_day + 1):
            if state.load[day] + length > cfg.max_daily_minutes:
                continue
            for idx, (a, b) in enumerate(state.free[day]):
                s = -(-max(a, ready) // cfg.slot_minutes) * cfg.slot_minutes
                while s + length <= b and scanned < MAX_SCAN:
                    scanned += 1
                    if (deadline is None or s + length <= deadline) and self.allows(state, tid, s, s + length):
                        key = (self.candidate_score(state, tid, s, s + length), -s)
                        if best is None or key > best[0]:
                            best = (key, day, idx, s)
                    s += cfg.slot_minutes
        return None if best is None else (best[1], (best[2], best[3]))

    # -- glass-box explanations ------------------------------------------------
    def block_notes(self, state):
        """``{(tid, start, end): [{"rule", "delta", "message"}]}`` for non-zero soft deltas."""
        notes = {}
        for tid, s, e, load, prev in self._walk(state):
            values = self._values(tid, s, e, load, prev)
            for i, b in enumerate(self.soft):
                if b.name in self.disabled:
                    continue
                key = (i, tid, s, e, load if b.rule.uses_state else None, prev if b.rule.uses_prev else None)
                d = self.soft_cache.get(key)
                if d is None:                # forgotten since the search, see CACHE_LIMIT
                    d = self._evaluate(b, values)
                if not d:
                    continue
                try:
                    info = b.rule.explain(values)
                except LispError:
                    info = {"message": f"Rule `{b.name}` {d:+g}"}
                notes.setdefault((tid, s, e), []).append(
                    {"rule": b.name, "delta": round(d, 2), "message": info["message"]})
        return notes

    def prune_trace(self, describe_slot, limit=12):
        out = []
        ranked = sorted(self.pruned.items(), key=lambda kv: (-kv[1][0], kv[0]))
        for (name, tid), (count, sample) in ranked[:limit]:
            b = self.by_name[name]
            _tid, s, e, load, prev = sample
            try:
                message = b.rule.explain(self._values(tid, s, e, load, prev))["message"]
            except LispError:
                message = f"Blocked by rule `{name}`"
            task = self.tasks.get(tid)
            out.append({"rule": name, "kind": "hard", "task_id": tid, "task": task.title if task else "",
                        "example_slot": describe_slot(s), "pruned_candidates": count, "message": message})
        return out

    def describe_rules(self, disabled):
        return [{"id": b.id, "name": b.name, "kind": b.kind, "priority": b.priority, "disabled": b.name in disabled}
                for b in self.by_name.values()]

    def summary(self, describe_slot):
        return {
            "rules": self.describe_rules(self.disabled),
            "evaluations": self.evaluations,
            "pruned_candidates": sum(v[0] for v in self.pruned.values()),
            "trace": self.prune_trace(describe_slot),
            "errors": [{"rule": k, "error": v} for k, v in self.disabled.items()],
        }


def left_out(name):
    """What a plan says about a rule that can't be used. The engine's own message helps nobody but a programmer."""
    return f"Your rule “{name.replace('-', ' ')}” was left out, because Syllabix couldn’t follow it."


def rule_events(events, cfg, day0, to_abs):
    """Calendar events as rules see them. Movable study blocks are left out; hidden and transparent
    events stay in (rules can test calendar-visible? / all-day-busy?)."""
    out = []
    for ev in events:
        if ev.is_study_block:
            continue
        try:
            if ev.is_all_day:
                first = ev.start.astimezone(cfg.tz).date() if hasattr(ev.start, "astimezone") else ev.start
                last = ev.end.astimezone(cfg.tz).date() if hasattr(ev.end, "astimezone") else ev.end
                start, end = (first - day0).days * DAY, max((last - day0).days, (first - day0).days + 1) * DAY
            else:
                start, end = to_abs(ev.start, cfg, day0), to_abs(ev.end, cfg, day0)
        except (AttributeError, TypeError, ValueError):
            continue
        if end <= start:
            continue
        out.append(RuleEvent(ev.title, start, end, all_day=ev.is_all_day,
                             busy=(ev.transparency or "opaque").lower() != "transparent",
                             visible=not ev.calendar_hidden))
    return out


def by_day(events, horizon_days):
    """Rule events by day index, for ``day-events``."""
    days = {}
    for ev in events:
        for d in range(max(0, ev.start // DAY), min(horizon_days, (ev.end - 1) // DAY + 1)):
            days.setdefault(d, []).append(ev)
    return {d: tuple(v) for d, v in days.items()}

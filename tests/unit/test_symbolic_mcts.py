"""Symbolic rules inside the MCTS scheduler: hard pruning, soft scoring, traces, robustness."""
import threading
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

import mcts_scheduler as m
import symbolic_policy
from lisp_engine import EvalTimeout, Now, Prefs, RuleBinding, Slot, State, Task, validate_program
from lisp_engine.rules import CompiledRule
from support.perf import cpu_clock
from support.samples import MONDAY_8AM as NOW, NEW_YORK as TZ, RULES, binding, scheduler_config

NO_LATE_MATH = RULES["no_late_math"]
AFTERNOON_HISTORY = RULES["afternoon_history"]


def cfg(**kw):
    return scheduler_config(NOW, TZ, **kw)


def busy(day, h1, m1, h2, m2, title="Class"):
    d = NOW + timedelta(days=day)
    return m.CalendarEvent(id=day * 100 + h1, title=title, start=d.replace(hour=h1, minute=m1),
                           end=d.replace(hour=h2, minute=m2))


def hours(block):
    t = datetime.fromisoformat(block["start"])
    return t.hour + t.minute / 60


def all_blocks(result):
    return [b for opt in result.options for b in opt["blocks"]]


# Days 0 and 1 are busy until 18:45, so only evenings are free; day 2 is wide open.
EVENINGS = [busy(0, 9, 0, 18, 45), busy(1, 9, 0, 18, 45)]
TASKS = [m.TaskSpec(id=1, title="Problem set", remaining_minutes=100, course="Math",
                    deadline=NOW + timedelta(days=3)),
         m.TaskSpec(id=2, title="Reading", remaining_minutes=50, course="History")]


def test_without_rules_math_lands_in_the_evening():
    res = m.optimize(TASKS, EVENINGS, cfg())
    assert any(b["task_id"] == 1 and hours(b) >= 19 for b in all_blocks(res))
    assert "symbolic" not in res.to_dict()          # no rules -> payload shape unchanged


def test_hard_rule_prunes_every_invalid_placement_in_every_option():
    rule = binding(NO_LATE_MATH)
    for seed in range(4):
        res = m.optimize(TASKS, EVENINGS, cfg(seed=seed), rules=[rule])
        math = [b for b in all_blocks(res) if b["task_id"] == 1]
        assert math, "math is still scheduled (on the free day)"
        assert all(hours(b) < 19 for b in math), [b["start"] for b in math]
        assert all(datetime.fromisoformat(b["start"]).date() == (NOW + timedelta(days=2)).date() for b in math)
        assert not res.options[0]["unscheduled"]


def test_hard_rule_beats_existing_blocks_and_seeds():
    # The student already has the math block at 19:00 today: it must not be kept.
    existing = [(1, NOW.replace(hour=19), NOW.replace(hour=19, minute=50))]
    res = m.optimize(TASKS, EVENINGS, cfg(), existing_blocks=existing, rules=[binding(NO_LATE_MATH)])
    assert all(not (b["task_id"] == 1 and hours(b) >= 19) for b in all_blocks(res))


def test_hard_rule_trace_explains_the_pruning():
    res = m.optimize(TASKS, EVENINGS, cfg(), rules=[binding(NO_LATE_MATH)])
    sym = res.to_dict()["symbolic"]
    assert sym["pruned_candidates"] > 0 and sym["evaluations"] > 0
    top = sym["trace"][0]
    assert top["rule"] == "no-late-math" and top["task_id"] == 1
    assert top["message"].startswith("Blocked by rule `no-late-math`: ")
    assert "slot-hour 19." in top["message"] and ">= 19.0" in top["message"]


def test_unsatisfiable_hard_rule_leaves_the_task_unscheduled_rather_than_breaking_it():
    never = binding(RULES["never_math"])
    res = m.optimize(TASKS, EVENINGS, cfg(), rules=[never])
    assert not any(b["task_id"] == 1 for b in all_blocks(res))
    assert res.options[0]["unscheduled"][0]["task_id"] == 1


def test_always_true_rule_changes_nothing():
    # Pruning that prunes nothing must not perturb the search (same seed, iteration-bound).
    plain = m.optimize(TASKS, EVENINGS, cfg())
    ruled = m.optimize(TASKS, EVENINGS, cfg(), rules=[binding(RULES["anything_goes"])])
    strip = lambda r: [[(b["task_id"], b["start"]) for b in o["blocks"]] for o in r.options]  # noqa: E731
    assert strip(plain) == strip(ruled)


def test_soft_rule_shifts_blocks_predictably():
    tasks = [m.TaskSpec(id=5, title="Reading", remaining_minutes=50, course="History")]
    one_day = cfg(horizon_days=1)
    before = m.optimize(tasks, [], one_day)
    after = m.optimize(tasks, [], one_day, rules=[binding(AFTERNOON_HISTORY)])
    assert hours(before.options[0]["blocks"][0]) < 15           # earliest/peak: the morning
    best = after.options[0]
    assert hours(best["blocks"][0]) >= 15                        # the rule moved it
    assert best["rule_score"] == 40 and best["components"]["rules"] > 0.5
    note = best["blocks"][0]["rules"][0]
    assert note["rule"] == "afternoon-history" and note["delta"] == 40
    assert note["message"].startswith("Rule `afternoon-history` +40: ")


def test_soft_penalty_avoids_context_switches():
    tasks = [m.TaskSpec(id=1, title="Calc", remaining_minutes=50, course="Math"),
             m.TaskSpec(id=2, title="Essay", remaining_minutes=50, course="History"),
             m.TaskSpec(id=3, title="Proofs", remaining_minutes=50, course="Math")]
    rule = binding(RULES["fewer_switches"])
    res = m.optimize(tasks, [], cfg(horizon_days=1, iterations=400), rules=[rule])
    best = res.options[0]
    assert best["rule_score"] == 0, [(b["title"], b["start_time"]) for b in best["blocks"]]


def test_soft_and_hard_rules_combine():
    res = m.optimize(TASKS, EVENINGS, cfg(), rules=[binding(NO_LATE_MATH, rid=1),
                                                    binding(AFTERNOON_HISTORY, rid=2)])
    blocks = res.options[0]["blocks"]
    assert all(not (b["task_id"] == 1 and hours(b) >= 19) for b in blocks)
    assert {r["name"] for r in res.symbolic["rules"]} == {"no-late-math", "afternoon-history"}


def test_a_rule_that_fails_at_runtime_is_skipped_with_a_warning():
    # Passes validation (no Chem task in the samples) but errors on a real Chem task.
    flaky = binding('(defrule chem-bug :hard (task) (if (string-equal (task-course task) "Chem") (car 5) t))')
    tasks = TASKS + [m.TaskSpec(id=9, title="Lab", remaining_minutes=50, course="Chem")]
    res = m.optimize(tasks, EVENINGS, cfg(), rules=[flaky])
    assert any(b["task_id"] == 9 for b in res.options[0]["blocks"])
    assert any("“chem bug” was left out" in w for w in res.warnings)
    assert res.symbolic["rules"][0]["disabled"] is True


def test_rules_keep_the_scheduler_within_its_time_budget(monkeypatch):
    tasks = [m.TaskSpec(id=i, title=f"T{i}", remaining_minutes=90 + 10 * (i % 4),
                        course=("Math", "History", "Physics", "Art")[i % 4], priority=1 + i % 3,
                        deadline=NOW + timedelta(days=2 + i % 10)) for i in range(1, 21)]
    rules = [binding(NO_LATE_MATH, rid=1), binding(AFTERNOON_HISTORY, rid=2),
             binding(RULES["daily_budget"], rid=3), binding(RULES["fewer_switches"], rid=4)]
    clock = cpu_clock(monkeypatch, m)
    monkeypatch.setattr(symbolic_policy, "MIN_RUN_SECONDS", float("inf"))       # dropping slow rules has tests of its own (below)

    def plan(seconds):
        started = clock()
        result = m.optimize(tasks, [], cfg(horizon_days=14, iterations=1500, time_budget_ms=1000 * seconds), rules=rules)
        return result, clock() - started
    # The yardstick is the work before the search. How long that takes depends on the processor and on coverage, how much
    # it is doesn't, and both slow down the search just as much.
    start, unit = plan(0)
    assert start.iterations == 0 and start.symbolic["evaluations"] < 20_000
    res, elapsed = plan(4 * unit)
    assert res.iterations >= 10 and elapsed < 8 * unit, (res.iterations, elapsed / unit)
    for b in all_blocks(res):
        assert not (b["title"] in {"T4", "T8", "T12", "T16", "T20"} and hours(b) >= 19)  # Math tasks


def test_policy_primitives_match_scheduler_state(monkeypatch):
    # The Slot/Task objects the policy builds expose the same facts the scheduler uses.
    monkeypatch.setenv("USE_GO_ENGINE", "0")
    seen = []
    probe = validate_program("""(defrule probe :hard (task slot state prefs now)
       (and (task-course task) (slot-day-of-week slot) (slot-load-today state slot)
            (or (task-due-in-hours task now) t) (or (is-peak-window? slot prefs) t)))""")

    class Spy:
        def __init__(self, rule):
            self.rule = rule
            self.uses_state, self.uses_prev = rule.uses_state, rule.uses_prev

        def allows(self, values):
            seen.append(values)
            return self.rule.allows(values)

    m.optimize(TASKS[:1], [], cfg(horizon_days=1),
               rules=[RuleBinding(1, "probe", "hard", 0, Spy(probe))])
    task, slot, state, prev, prefs, now, _profile = seen[0]
    assert isinstance(task, Task) and task.course == "Math" and task.duration == 100
    assert isinstance(slot, Slot) and slot.weekday == 0 and slot.date == "2027-01-04"
    assert isinstance(state, State) and isinstance(prefs, Prefs) and isinstance(now, Now)
    assert prefs.peak_start == 9 * 60 and now.abs == 8 * 60


@pytest.mark.parametrize("profile", list(m.PROFILES))
def test_every_profile_respects_hard_rules(profile):
    res = m.optimize(TASKS, EVENINGS, cfg(profiles=(profile,)), rules=[binding(NO_LATE_MATH)])
    assert all(not (b["task_id"] == 1 and hours(b) >= 19) for b in all_blocks(res))


def test_a_rule_that_runs_out_of_time_while_it_explains_itself_is_still_named(monkeypatch):
    """The plan is finished by then: a missing detail is no reason to lose it."""
    monkeypatch.setenv("USE_GO_ENGINE", "0")

    def too_slow(_rule, _values):
        raise EvalTimeout("rule took longer than 5 ms")
    monkeypatch.setattr(CompiledRule, "explain", too_slow)
    res = m.optimize(TASKS, EVENINGS, cfg(), rules=[binding(NO_LATE_MATH, rid=1), binding(AFTERNOON_HISTORY, rid=2)])
    assert {t["message"] for t in res.symbolic["trace"]} == {"Blocked by rule `no-late-math`"}
    notes = [note for b in res.options[0]["blocks"] for note in b.get("rules") or ()]
    assert notes and {n["message"] for n in notes} == {"Rule `afternoon-history` +40"}


def test_remembered_rule_results_are_limited_and_forgetting_them_changes_nothing(monkeypatch):
    monkeypatch.setenv("USE_GO_ENGINE", "0")
    rules = [binding(NO_LATE_MATH, rid=1), binding(AFTERNOON_HISTORY, rid=2)]
    plans = lambda r: [[(b["task_id"], b["start"], b.get("rules")) for b in o["blocks"]] for o in r.options]  # noqa: E731
    before = m.optimize(TASKS, EVENINGS, cfg(), rules=rules)
    assert any(notes for plan in plans(before) for _task, _start, notes in plan)                # what a soft rule says about a block
    for limit in (0, 3, 11, 21, 34, 20):
        monkeypatch.setattr(symbolic_policy, "CACHE_LIMIT", limit)
        after = m.optimize(TASKS, EVENINGS, cfg(), rules=rules)
        assert plans(before) == plans(after) and after.symbolic["evaluations"] > before.symbolic["evaluations"]
    problem = m.build_problem(TASKS, EVENINGS, cfg(), rules)[0]
    for start in range(9 * 60, 21 * 60, 5):
        problem.policy.allows(problem.initial_state(), 1, start, start + 50)
        problem.policy.candidate_score(problem.initial_state(), 2, start, start + 50)
    assert 0 < len(problem.policy.hard_cache) <= 21 and 0 < len(problem.policy.soft_cache) <= 21


def test_a_slow_rule_is_dropped_before_it_can_hold_the_server(monkeypatch):
    """Every evaluation stays within its own limits, but a plan needs thousands: one such rule used to
    turn a 0.4 s rebalance into 45 s."""
    monkeypatch.setenv("USE_GO_ENGINE", "0")
    clock = [0.0]
    monkeypatch.setattr("symbolic_policy.thread_time", lambda: clock[0])

    def rule(seconds, verdict):
        def allows(_values):
            clock[0] += seconds
            return verdict
        return SimpleNamespace(allows=allows, explain=lambda _values: {"message": ""}, uses_state=False, uses_prev=False)

    slow, cheap = rule(0.004, False), rule(0.00001, True)
    for budget_ms, limit in ((400, 2.0), (2000, 6.0)):
        clock[0] = 0.0
        rules = [RuleBinding(1, "slow", "hard", 0, slow), RuleBinding(2, "cheap", "hard", 0, cheap)]
        res = m.optimize(TASKS, [], cfg(horizon_days=14, slot_minutes=5, iterations=2, time_budget_ms=budget_ms), rules=rules)
        assert limit < clock[0] < limit + 0.1
        assert res.symbolic["errors"] == [{"rule": "slow", "error": "EvalTimeout: rule is too slow to check for every possible time"}]
        assert {r["name"]: r["disabled"] for r in res.symbolic["rules"]} == {"slow": True, "cheap": False}
        assert any(w.startswith("Your rule “slow” was left out, because it doesn’t work: ") for w in res.warnings) and not res.options[0]["unscheduled"]


def test_a_busy_server_does_not_cost_a_student_their_rules(monkeypatch):
    """That limit is processor time. By the wall clock, rules that cost nothing were "too slow" as soon as the server had
    done something else for two seconds, and the plan ignored them."""
    monkeypatch.setenv("USE_GO_ENGINE", "0")
    monkeypatch.setattr("symbolic_policy.MIN_RUN_SECONDS", 1.0)
    rule, waits = binding(NO_LATE_MATH).rule, iter([1.1])

    def other_work_comes_first(values):
        threading.Event().wait(next(waits, 0))
        return rule.allows(values)
    patient = SimpleNamespace(allows=other_work_comes_first, explain=rule.explain, uses_state=False, uses_prev=False)
    res = m.optimize(TASKS[:1], [], cfg(horizon_days=1, iterations=1, time_budget_ms=100), rules=[RuleBinding(1, "no-late-math", "hard", 0, patient)])
    assert next(waits, None) is None and res.symbolic["errors"] == []

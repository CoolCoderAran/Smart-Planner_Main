"""Symbolic rules inside the MCTS scheduler: hard pruning, soft scoring, traces, robustness.

    python -m pytest tests/test_symbolic_mcts.py -q
"""
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

import mcts_scheduler as m
from lisp_engine import Now, Prefs, RuleBinding, Slot, State, Task, validate_program

TZ = ZoneInfo("America/New_York")
NOW = datetime(2027, 1, 4, 8, 0, tzinfo=TZ)          # a Monday morning

NO_LATE_MATH = """(defrule no-late-math :hard "No math after 7 PM." (task slot)
  (not (and (string-equal (task-course task) "Math") (>= (slot-hour slot) 19.0))))"""
AFTERNOON_HISTORY = """(defrule afternoon-history :soft (task slot)
  (if (and (string-equal (task-course task) "History") (>= (slot-hour slot) 15.0)) 40 0))"""


def binding(src, priority=0, rid=1):
    rule = validate_program(src)
    return RuleBinding(rid, rule.name, rule.kind, priority, rule)


def cfg(**kw):
    base = dict(tz=TZ, now=NOW, horizon_days=3, work_start=9 * 60, work_end=22 * 60,
                iterations=250, time_budget_ms=5000, seed=7)
    base.update(kw)
    return m.SchedulerConfig(**base)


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
    never = binding('(defrule never-math :hard (task) (not (string-equal (task-course task) "Math")))')
    res = m.optimize(TASKS, EVENINGS, cfg(), rules=[never])
    assert not any(b["task_id"] == 1 for b in all_blocks(res))
    assert res.options[0]["unscheduled"][0]["task_id"] == 1


def test_always_true_rule_changes_nothing():
    # Pruning that prunes nothing must not perturb the search (same seed, iteration-bound).
    plain = m.optimize(TASKS, EVENINGS, cfg())
    ruled = m.optimize(TASKS, EVENINGS, cfg(), rules=[binding("(defrule anything-goes :hard (task) t)")])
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
    rule = binding("(defrule fewer-switches :soft (task prev-task) (if (context-switch? prev-task task) -40 0))")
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
    assert any("chem-bug" in w for w in res.warnings)
    assert res.symbolic["rules"][0]["disabled"] is True


def test_rules_keep_the_scheduler_within_its_time_budget():
    tasks = [m.TaskSpec(id=i, title=f"T{i}", remaining_minutes=90 + 10 * (i % 4),
                        course=("Math", "History", "Physics", "Art")[i % 4], priority=1 + i % 3,
                        deadline=NOW + timedelta(days=2 + i % 10)) for i in range(1, 21)]
    rules = [binding(NO_LATE_MATH, rid=1), binding(AFTERNOON_HISTORY, rid=2),
             binding("""(defrule budget :soft (task slot state)
                (if (> (+ (slot-load-today state slot) (slot-minutes slot)) 180) -100 0))""", rid=3),
             binding("(defrule fewer-switches :soft (task prev-task) (if (context-switch? prev-task task) -40 0))",
                     rid=4)]
    config = cfg(horizon_days=14, iterations=1500, time_budget_ms=400)
    t0 = time.perf_counter()
    res = m.optimize(tasks, [], config, rules=rules)
    elapsed = time.perf_counter() - t0
    assert elapsed < 1.5, elapsed
    assert res.iterations > 10
    for b in all_blocks(res):
        assert not (b["title"] in {"T4", "T8", "T12", "T16", "T20"} and hours(b) >= 19)  # Math tasks


def test_policy_primitives_match_scheduler_state():
    # The Slot/Task objects the policy builds expose the same facts the scheduler uses.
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

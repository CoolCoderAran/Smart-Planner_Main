"""Predictive risk engine + Rescue my week (backend/crisis_recovery.py): breach probabilities,
forecasts, DAG bottlenecks, the three Pareto plans and their invariants. (The solver hooks it
relies on, release times and energy curves, live in test_mcts_scheduler.py.)"""
import copy
from datetime import datetime, timedelta

import pytest

import crisis_recovery as cr
import mcts_scheduler as m
from lisp_engine import RuleBinding, validate_program
from support.plans import validate_plan
from support.samples import MONDAY_8AM as NOW, NEW_YORK as TZ, crunch_week


def cfg(**kw):
    base = dict(tz=TZ, now=NOW, horizon_days=7, work_start=9 * 60, work_end=21 * 60, max_daily_minutes=240,
                iterations=200, time_budget_ms=5000, seed=3)
    base.update(kw)
    return m.SchedulerConfig(**base)


def crunch():
    return crunch_week(NOW)


# ---------------------------------------------------------------------------- breach model
def test_breach_probability_model():
    assert cr.breach_probability(0, 100, 0.3) == 0.0
    assert cr.breach_probability(100, 0, 0.3) == 1.0
    # capacity == expected demand: a bit under a coin flip (the lognormal's median is below its mean)
    assert 0.4 < cr.breach_probability(100, 100, 0.3) < 0.5
    ps = [cr.breach_probability(100, k, 0.3) for k in (80, 100, 130, 200)]
    assert ps == sorted(ps, reverse=True) and ps[-1] < 0.05            # more room -> less risk
    assert cr.breach_probability(100, 130, 0.6) > cr.breach_probability(100, 130, 0.2)   # unreliable estimates -> more risk
    assert cr.breach_probability(100, 130, 0.3, n=10) < cr.breach_probability(100, 130, 0.3, n=1)  # errors partly average out


# ---------------------------------------------------------------------------- forecast
def test_relaxed_week_is_on_track():
    f = cr.forecast([m.TaskSpec(1, "Essay", 90, deadline=NOW + timedelta(days=5))], [], cfg(), sustainable_minutes=180)
    assert f["summary"]["at_risk"] == 0 and f["summary"]["spike_days"] == 0
    assert f["summary"]["headline"].startswith("On track") and not f["summary"]["rescue_recommended"]


def test_overloaded_week_flags_deadlines_and_pace():
    tasks = [m.TaskSpec(i, f"Problem set {i}", 400, deadline=NOW + timedelta(days=2), priority=1) for i in (1, 2)]
    f = cr.forecast(tasks, [], cfg(), sustainable_minutes=120)
    assert f["summary"]["high"] == 2 and all(d["probability"] >= 0.6 for d in f["deadlines"])
    assert f["required_daily_pace"]["alert"] and f["required_daily_pace"]["minutes"] > 240
    assert f["summary"]["spike_days"] == 0                                   # the scheduler itself never fills a day beyond the limit


def test_planned_blocks_drive_the_load_view():
    """A day is too full above the student's own daily limit (240 minutes here), not already above their usual pace: Syllabix
    used to call the days overloaded that it had just planned itself."""
    planned = {(NOW + timedelta(days=n)).date().isoformat(): minutes for n, minutes in ((1, 241), (2, 240), (3, 200))}
    f = cr.forecast([m.TaskSpec(1, "Essay", 60, deadline=NOW + timedelta(days=5))], [], cfg(), 100, planned_by_day=planned)
    spike = [x for x in f["load"] if x["spike"]]
    assert [x["date"] for x in spike] == [(NOW + timedelta(days=1)).date().isoformat()]
    assert f["summary"]["headline"] == "1 day over your limit" and f["summary"]["rescue_recommended"]


def test_dag_bottleneck_detection():
    tasks, events = crunch()
    f = cr.forecast(tasks, events, cfg(), sustainable_minutes=150)
    top = f["bottlenecks"][0]
    assert top["task_id"] == 1 and top["severity"] == "alert"
    assert {c["task_id"] for c in top["cascades_to"]} == {2, 3}
    assert "slips a day" in top["message"]


def test_prerequisites_inherit_their_dependents_deadline():
    # The prerequisite has no deadline of its own but must finish before a tight dependent.
    tasks = [m.TaskSpec(1, "Collect data", 400), m.TaskSpec(2, "Report", 300, deadline=NOW + timedelta(days=1, hours=12),
                                                              depends_on=(1,))]
    f = cr.forecast(tasks, [], cfg(), sustainable_minutes=200)
    report = next(d for d in f["deadlines"] if d["task_id"] == 2)
    assert report["demand_minutes"] >= 700 and report["level"] == "high"


def test_fingerprint_changes_with_inputs():
    tasks, events = crunch()
    a = cr.fingerprint(tasks, events, [], cfg(), 150)
    assert a == cr.fingerprint(tasks, events, [], cfg(), 150)
    assert a != cr.fingerprint(tasks[:-1], events, [], cfg(), 150)
    assert a != cr.fingerprint(tasks, events[:1], [], cfg(), 150)


# ---------------------------------------------------------------------------- rescue
@pytest.fixture(scope="module")
def plans():
    tasks, events = crunch()
    existing = [(4, (NOW + timedelta(days=5)).replace(hour=10), (NOW + timedelta(days=5)).replace(hour=10, minute=50))]
    soft = validate_program('(defrule history-evening :soft (task slot) (if (and (string-equal (task-course task) "History") (>= (slot-hour slot) 18)) 30 0))')
    hard = validate_program('(defrule no-late-stats :hard (task slot) (not (and (string-equal (task-course task) "Stats") (>= (slot-hour slot) 20.0))))')
    rules = [RuleBinding(1, "history-evening", "soft", 0, soft), RuleBinding(2, "no-late-stats", "hard", 0, hard)]
    events_before = copy.deepcopy(events)
    result = cr.propose(tasks, events, cfg(), existing=existing, rules=rules, sustainable_minutes=150)
    return tasks, events, events_before, existing, result


def test_three_plans_side_by_side(plans):
    _t, _e, _b, _x, result = plans
    assert [p["key"] for p in result] == ["minimal_churn", "protected", "sprint"]
    assert all({"missed_minutes", "moved_blocks", "peak_daily_minutes"} <= set(p["metrics"]) for p in result)
    assert any(p["pareto_optimal"] for p in result)


def test_the_plans_have_names_and_sentences_for_students(plans):
    *_x, result = plans
    assert [p["name"] for p in result] == ["Fewest changes", "Lighter days", "Deadlines first"]
    assert result[1]["note"] == "At most 2 h 30 min of study a day, with breaks of 25 minutes."
    assert [p["wishes_left_out"] for p in result] == [[], [], ["history evening"]] and "wishes" in result[2]["note"]
    assert "wishes" not in cr.propose(*crunch(), cfg())[2]["note"]                            # without any there is nothing to leave out


def test_plans_are_valid_and_prerequisite_safe(plans):
    tasks, events, _b, _x, result = plans
    for p in result:
        assert validate_plan(p["option"], tasks, events, cfg()) == [], p["key"]


def test_calendar_events_are_never_dropped_or_moved(plans):
    _t, events, before, _x, result = plans
    assert events == before                                               # inputs untouched
    for p in result:
        assert all(b["task_id"] in {1, 2, 3, 4, 5} for b in p["option"]["blocks"])   # plans only hold study blocks


def test_minimal_churn_keeps_what_still_works(plans):
    *_x, result = plans
    assert result[0]["metrics"]["moved_blocks"] == 0


def test_protected_plan_caps_the_day_and_flags_deferrals(plans):
    tasks, *_x, result = plans
    protected = result[1]
    assert protected["metrics"]["peak_daily_minutes"] <= 150
    by_id = {t.id: t for t in tasks}
    assert all(by_id[d["task_id"]].priority >= 3 or by_id[d["task_id"]].deadline is None for d in protected["deferred"])


def test_sprint_relaxes_soft_rules_only_and_puts_p1_first(plans):
    *_x, result = plans
    sprint = result[2]
    assert sprint["overridden_rules"] == ["history-evening"]
    for b in sprint["option"]["blocks"]:
        if b["task_id"] in (1, 2, 3):
            assert datetime.fromisoformat(b["start"]).hour < 20             # the hard rule still holds
    assert sprint["metrics"]["p1_missed"] <= min(p["metrics"]["p1_missed"] for p in result)


def test_work_that_is_not_due_in_the_days_planned_is_not_missed():
    tasks = [m.TaskSpec(1, "Essay", 60, deadline=NOW + timedelta(days=2)),
             m.TaskSpec(2, "Term paper", 3000, deadline=NOW + timedelta(days=21), priority=1),
             m.TaskSpec(3, "Sort the notes", 3000)]
    for p in cr.propose(tasks, [], cfg(), sustainable_minutes=150):
        assert {u["task_id"] for u in p["option"]["unscheduled"]} & {2, 3}, p["key"]         # there is no room for all of it
        assert [p["metrics"][k] for k in ("missed_minutes", "deadlines_missed", "p1_missed")] == [0, 0, 0], p["key"]
    tasks.append(m.TaskSpec(4, "Lab report", 3000, deadline=NOW + timedelta(days=3), priority=1))
    for p in cr.propose(tasks, [], cfg(), sustainable_minutes=150):
        assert 1 <= p["metrics"]["p1_missed"] <= p["metrics"]["deadlines_missed"] <= 2 and p["metrics"]["missed_minutes"] > 1500, p["key"]


def test_pareto_flags():
    mk = lambda a, b, c: {"metrics": {"missed_minutes": a, "moved_blocks": b, "peak_daily_minutes": c}}  # noqa: E731
    out = cr._pareto([mk(0, 5, 200), mk(10, 0, 150), mk(10, 6, 240)])
    assert [p["pareto_optimal"] for p in out] == [True, True, False]


# ---------------------------------------------------------------------------- the validator itself
def _block(task_id, title, start, minutes=50):
    return {"task_id": task_id, "title": title, "start": start.isoformat(),
            "end": (start + timedelta(minutes=minutes)).isoformat()}


def test_validate_plan_catches_every_kind_of_broken_plan():
    tasks, events = crunch()
    tomorrow = (NOW + timedelta(days=1)).replace(hour=9)
    broken = {"blocks": [_block(1, "Data cleaning", NOW - timedelta(hours=2)),                 # in the past
                         _block(2, "Results section", tomorrow),                                 # before its prerequisite ends
                         _block(1, "Data cleaning", tomorrow + timedelta(hours=2)),
                         _block(4, "Reading", (NOW + timedelta(days=1)).replace(hour=14))]}      # inside the 13-17 lab
    problems = validate_plan(broken, tasks, events, cfg())
    assert any("starts in the past" in p for p in problems)
    assert any("before its prerequisite finishes" in p for p in problems)
    assert any("overlaps the calendar event Lab" in p for p in problems)


def test_validate_plan_ignores_free_hidden_and_all_day_events():
    tasks, _events = crunch()
    slot = (NOW + timedelta(days=1)).replace(hour=10)
    events = [m.CalendarEvent(1, start=slot, end=slot + timedelta(hours=1), transparency="transparent", title="Free"),
              m.CalendarEvent(2, start=slot, end=slot + timedelta(hours=1), calendar_hidden=True, title="Hidden"),
              m.CalendarEvent(3, start=slot.replace(hour=0), end=slot.replace(hour=0) + timedelta(days=1), is_all_day=True)]
    assert validate_plan({"blocks": [_block(4, "Reading", slot)]}, tasks, events, cfg()) == []


def test_empty_week_forecast_is_calm():
    f = cr.forecast([], [], cfg(), sustainable_minutes=180)
    assert f["deadlines"] == [] and f["bottlenecks"] == [] and f["summary"]["at_risk"] == 0
    assert not f["summary"]["rescue_recommended"]


def test_compact_payload_keeps_the_top_risks_only():
    tasks = [m.TaskSpec(i, f"Problem set {i}", 400, deadline=NOW + timedelta(days=2), priority=1) for i in range(1, 6)]
    full = cr.forecast(tasks, [], cfg(), sustainable_minutes=120)
    small = cr.compact(full)
    assert set(small) == {"summary", "top_risks", "next_spike", "top_bottleneck", "required_daily_pace"}
    assert len(small["top_risks"]) <= 3 and small["summary"] == full["summary"]

"""Predictive risk engine + Rescue My Week (backend/crisis_recovery.py) and the solver hooks it uses.

    python -m pytest tests/test_crisis_recovery.py -q
"""
import copy
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

import crisis_recovery as cr
import mcts_scheduler as m
from lisp_engine import RuleBinding, validate_program

TZ = ZoneInfo("America/New_York")
NOW = datetime(2027, 1, 4, 8, 0, tzinfo=TZ)      # Monday morning


def cfg(**kw):
    base = dict(tz=TZ, now=NOW, horizon_days=7, work_start=9 * 60, work_end=21 * 60, max_daily_minutes=240,
                iterations=200, time_budget_ms=5000, seed=3)
    base.update(kw)
    return m.SchedulerConfig(**base)


def crunch():
    tasks = [m.TaskSpec(1, "Data cleaning", 300, deadline=NOW + timedelta(days=2), priority=1, course="Stats"),
             m.TaskSpec(2, "Results section", 240, deadline=NOW + timedelta(days=3), priority=1, depends_on=(1,)),
             m.TaskSpec(3, "Discussion", 200, deadline=NOW + timedelta(days=4), priority=2, depends_on=(1,)),
             m.TaskSpec(4, "Reading", 120, deadline=NOW + timedelta(days=6), priority=3, course="History"),
             m.TaskSpec(5, "Optional extra credit", 180, priority=3)]
    events = [m.CalendarEvent(id=11, title="Lecture", start=NOW.replace(hour=9), end=NOW.replace(hour=15)),
              m.CalendarEvent(id=12, title="Lab", start=(NOW + timedelta(days=1)).replace(hour=13),
                              end=(NOW + timedelta(days=1)).replace(hour=17))]
    return tasks, events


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


def test_overloaded_week_flags_deadlines_spikes_and_pace():
    tasks = [m.TaskSpec(i, f"Problem set {i}", 400, deadline=NOW + timedelta(days=2), priority=1) for i in (1, 2)]
    f = cr.forecast(tasks, [], cfg(), sustainable_minutes=120)
    assert f["summary"]["high"] == 2 and all(d["probability"] >= 0.6 for d in f["deadlines"])
    assert f["summary"]["spike_days"] >= 1 and all(x["ratio"] > 1.3 for x in f["load"] if x["spike"])
    assert f["required_daily_pace"]["alert"] and f["required_daily_pace"]["minutes"] > 1.3 * 120


def test_planned_blocks_drive_the_load_view():
    planned = {(NOW + timedelta(days=1)).date().isoformat(): 300}
    f = cr.forecast([m.TaskSpec(1, "Essay", 60, deadline=NOW + timedelta(days=5))], [], cfg(), 180, planned_by_day=planned)
    spike = [x for x in f["load"] if x["spike"]]
    assert [x["date"] for x in spike] == [(NOW + timedelta(days=1)).date().isoformat()]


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


def test_plans_are_valid_and_prerequisite_safe(plans):
    tasks, events, _b, _x, result = plans
    for p in result:
        assert cr.validate_plan(p["option"], tasks, events, cfg()) == [], p["key"]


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


def test_pareto_flags():
    mk = lambda a, b, c: {"metrics": {"missed_minutes": a, "moved_blocks": b, "peak_daily_minutes": c}}  # noqa: E731
    out = cr._pareto([mk(0, 5, 200), mk(10, 0, 150), mk(10, 6, 240)])
    assert [p["pareto_optimal"] for p in out] == [True, True, False]


# ---------------------------------------------------------------------------- solver hooks
def test_release_time_is_respected():
    release = NOW + timedelta(days=2, hours=2)
    res = m.optimize([m.TaskSpec(9, "Review: Bio", 30, deadline=NOW + timedelta(days=3), release=release)], [], cfg())
    starts = [datetime.fromisoformat(b["start"]) for b in res.options[0]["blocks"]]
    assert starts and all(s >= release for s in starts)


def test_energy_curve_steers_the_reward():
    curve = tuple(1.0 if 18 <= h <= 20 else 0.1 for h in range(24))
    tasks = [m.TaskSpec(1, "Hard proof", 100, priority=1, difficulty=3, deadline=NOW + timedelta(days=1, hours=23))]
    plain = m.optimize(tasks, [], cfg(horizon_days=2))
    tuned = m.optimize(tasks, [], cfg(horizon_days=2, energy_curve=curve))
    hours = lambda r: [datetime.fromisoformat(b["start"]).hour for b in r.options[0]["blocks"]]  # noqa: E731
    assert max(hours(plain)) < 12                                     # default peak window: mornings
    assert all(18 <= h <= 20 for h in hours(tuned))                    # learned energy: the student's evenings
    assert tuned.options[0]["components"]["peak"] == 1.0

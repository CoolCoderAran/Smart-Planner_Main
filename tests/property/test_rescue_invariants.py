"""Property-based tests for Rescue My Week (backend/crisis_recovery.py): for random over-full
weeks (DAG prerequisites, existing blocks, busy calendars, hard + soft rules) every one of the
three plans is valid (prerequisites, calendar, nothing in the past), respects every HARD rule
(Sprint relaxes soft rules only), never double-books, and the Pareto flags are consistent."""
from datetime import datetime, timedelta

import pytest
from hypothesis import given
from hypothesis import strategies as st

import crisis_recovery as cr
import mcts_scheduler as m
from support.plans import validate_plan
from support.samples import NEW_YORK, RULES, binding

NOW = datetime(2027, 1, 4, 8, 0, tzinfo=NEW_YORK)
HARD = {"no_late_math": binding(RULES["no_late_math"], rid=1), "no_weekend_stats": binding(RULES["no_weekend_stats"], rid=2),
        "no_early_anything": binding(RULES["no_early_anything"], rid=3)}
SOFT = {"afternoon_history": binding(RULES["afternoon_history"], rid=4)}


@pytest.fixture(scope="module", autouse=True)
def small_search_budget():
    """Rescue hard-codes 400 iterations / 900 ms per plan; a property needs hundreds of runs."""
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(cr, "RESCUE_ITERATIONS", 30)
        mp.setattr(cr, "RESCUE_BUDGET_MS", 5000)
        yield


@st.composite
def crunches(draw):
    n = draw(st.integers(1, 5))
    tasks = []
    for i in range(1, n + 1):
        deps = tuple(sorted(d for d in draw(st.sets(st.integers(1, i - 1), max_size=2)) if d < i)) if i > 1 else ()
        tasks.append(m.TaskSpec(i, f"T{i}", draw(st.integers(30, 480)), priority=draw(st.integers(1, 3)),
                                deadline=None if draw(st.booleans()) else NOW + timedelta(days=draw(st.integers(1, 6)), hours=draw(st.integers(0, 12))),
                                depends_on=deps, course=draw(st.sampled_from(["Math", "Stats", "History", ""]))))
    events = []
    for j in range(draw(st.integers(0, 3))):
        start = (NOW + timedelta(days=draw(st.integers(0, 5)))).replace(hour=draw(st.integers(9, 18)))
        events.append(m.CalendarEvent(50 + j, start=start, end=start + timedelta(minutes=draw(st.integers(30, 180))), title=f"Class {j}"))
    existing = []
    for t in draw(st.lists(st.sampled_from(tasks), max_size=3)):
        start = (NOW + timedelta(days=draw(st.integers(0, 5)))).replace(hour=draw(st.integers(9, 19)), minute=0)
        existing.append((t.id, start, start + timedelta(minutes=50)))
    hard = draw(st.lists(st.sampled_from(sorted(HARD)), unique=True, max_size=2))
    cfg = m.SchedulerConfig(tz=NEW_YORK, now=NOW, horizon_days=7, work_start=9 * 60, work_end=21 * 60,
                            max_daily_minutes=draw(st.integers(120, 360)), iterations=30, time_budget_ms=5000,
                            seed=draw(st.integers(0, 999)))
    rules = [HARD[k] for k in hard] + ([SOFT["afternoon_history"]] if draw(st.booleans()) else [])
    return tasks, events, existing, hard, rules, cfg


@given(crunches())
def test_all_three_plans_are_valid_rule_safe_and_consistent(world):
    tasks, events, existing, hard, rules, cfg = world
    plans = cr.propose(tasks, events, cfg, existing=existing, rules=rules, sustainable_minutes=150)
    assert [p["key"] for p in plans] == ["minimal_churn", "protected", "sprint"]
    assert any(p["pareto_optimal"] for p in plans)
    by_id = {t.id: t for t in tasks}
    for p in plans:
        assert validate_plan(p["option"], tasks, events, cfg) == [], p["key"]
        blocks = sorted(p["option"]["blocks"], key=lambda b: b["start"])
        spans = [(datetime.fromisoformat(b["start"]), datetime.fromisoformat(b["end"])) for b in blocks]
        assert all(e > s for s, e in spans)
        assert all(s2 >= e1 for (_s1, e1), (s2, _e2) in zip(spans, spans[1:])), p["key"]        # no double booking
        for b, (s, _e) in zip(blocks, spans):
            local, course = s.astimezone(NEW_YORK), by_id[b["task_id"]].course.lower()
            hour = local.hour + local.minute / 60
            assert not ("no_late_math" in hard and course == "math" and hour >= 19.0), (p["key"], b)
            assert not ("no_weekend_stats" in hard and course == "stats" and local.weekday() >= 5), (p["key"], b)
            assert not ("no_early_anything" in hard and hour < 10.0), (p["key"], b)
        if p["key"] == "sprint":
            assert set(p["overridden_rules"]) == {r.name for r in rules if r.kind == "soft"}
        if p["key"] == "protected":
            daily = {}
            for b, (s, _e) in zip(blocks, spans):
                daily[s.astimezone(NEW_YORK).date()] = daily.get(s.astimezone(NEW_YORK).date(), 0) + b["minutes"]
            assert all(v <= max(60, min(cfg.max_daily_minutes, 150)) for v in daily.values())

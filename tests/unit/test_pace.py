"""How full the days of a plan get (backend/pace.py): the usual pace first, more only if a deadline needs it."""
from datetime import timedelta

import pytest

import crisis_recovery
import mcts_scheduler as m
import pace
from support.samples import MONDAY_8AM as NOW, NEW_YORK as TZ


def cfg(**kw):
    return m.SchedulerConfig(**{**dict(tz=TZ, now=NOW, horizon_days=7, work_start=9 * 60, work_end=21 * 60, max_daily_minutes=240, iterations=60,
                                       time_budget_ms=20_000, seed=3, profiles=("recommended",)), **kw})


def fullest(result):
    return max(d["scheduled_minutes"] for d in result.options[0]["day_metrics"])


def work(minutes, days, n=1, **kw):
    return [m.TaskSpec(i, f"Task {i}", minutes, deadline=days and NOW + timedelta(days=days), **kw) for i in range(1, n + 1)]


def test_a_week_with_time_to_spare_stays_at_the_usual_pace():
    result, used = pace.plan(work(300, 6, 2), [], cfg(), usual=90)
    assert used.max_daily_minutes == 100 and fullest(result) <= 100 and not result.options[0]["unscheduled"]      # two blocks of 50
    assert pace.words(cfg(), used, 90) == "Your days stay about as full as usual: up to 1 h 40 min of study."


def test_a_deadline_makes_the_days_fuller_but_never_fuller_than_the_limit():
    result, used = pace.plan(work(290, 2), [], cfg(), usual=90)                            # Monday and Tuesday: 200 would be the usual
    assert used.max_daily_minutes == 200 and not result.options[0]["unscheduled"] and result.options[0]["late_blocks"] == 0
    assert pace.words(cfg(), used, 90) == "Up to 3 h 20 min of study a day. With 1 h 40 min, about your usual pace, more work would miss its deadline."
    result, used = pace.plan(work(430, 2), [], cfg(), usual=90)
    assert used.max_daily_minutes == 240 and fullest(result) <= 240 and not result.options[0]["unscheduled"]


def test_work_without_a_deadline_is_no_reason_to_study_more():
    result, used = pace.plan(work(3000, None), [], cfg(), usual=90)
    assert used.max_daily_minutes == 100 and result.options[0]["unscheduled"]


def test_if_nothing_helps_the_days_stay_as_they_are():
    tasks = work(100, -1)                                                                  # it was due yesterday: late in every plan
    _result, used = pace.plan(tasks, [], cfg(), usual=90)
    assert used.max_daily_minutes == 100


@pytest.mark.parametrize("usual, limit, first", [(None, 240, 240), (20, 240, 100), (100, 240, 100), (101, 240, 150), (400, 240, 240), (50, 45, 45)])
def test_a_usual_day_is_whole_blocks_between_an_hour_and_the_limit(usual, limit, first):
    _result, used = pace.plan(work(30, 5), [], cfg(max_daily_minutes=limit), usual=usual)
    assert used.max_daily_minutes == first
    assert bool(pace.words(cfg(max_daily_minutes=limit), used, usual)) is (usual is not None)


def test_the_plan_that_misses_least_wins(monkeypatch):
    """More room can also make a search end somewhere worse: then the calmer plan stays."""
    missed = iter([90, 40, 60])
    monkeypatch.setattr(crisis_recovery, "missed_minutes", lambda option, due: next(missed))
    _result, used = pace.plan(work(30, 5), [], cfg(), usual=100)
    assert used.max_daily_minutes == 200

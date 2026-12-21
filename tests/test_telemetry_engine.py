"""Self-calibrating velocity & energy profiler (backend/telemetry_engine.py).

    python -m pytest tests/test_telemetry_engine.py -q
"""
import math
from datetime import datetime, timedelta, timezone

import pytest

import telemetry_engine as te
from lisp_engine import Now, Prefs, Slot, State, Task, validate_program

NOW = datetime(2027, 3, 1, 12, tzinfo=timezone.utc)


def obs(ratio, est=60, course="Calc", days_ago=1):
    return te.Observation(est, max(1, int(round(est * ratio))), course, NOW - timedelta(days=days_ago))


def sess(hour, completed=True, active=50, paused=0, day="2027-02-27", days_ago=2):
    return te.SessionSample(hour, day, completed, active, paused, NOW - timedelta(days=days_ago))


def test_no_history_means_no_adjustment():
    p = te.build_profile([], now=NOW)
    c = te.calibrate(p, 60, "Calc")
    assert (c["minutes"], c["multiplier"], c["basis"]) == (60, 1.0, "none")
    assert p.relative_energy() is None and p.sustainable_daily_minutes is None


@pytest.mark.parametrize("true_ratio", [0.82, 1.0, 1.45, 2.0])
def test_multiplier_converges_to_the_true_ratio(true_ratio):
    errors = []
    for n in (1, 3, 10, 100):
        p = te.build_profile([obs(true_ratio, days_ago=i % 5) for i in range(n)], now=NOW)
        errors.append(abs(p.global_.multiplier - true_ratio))
    assert errors == sorted(errors, reverse=True) or errors[-1] < 1e-9       # error shrinks with evidence
    assert errors[-1] / true_ratio < 0.03                                    # within 3% after 100 sessions


def test_shrinkage_toward_one_with_little_evidence():
    one = te.build_profile([obs(2.0)], now=NOW).global_.multiplier
    many = te.build_profile([obs(2.0) for _ in range(20)], now=NOW).global_.multiplier
    assert 1.0 < one < many <= 2.0


def test_one_forgotten_four_hour_timer_does_not_wreck_estimates():
    normal = [obs(1.0 + 0.05 * (i % 3 - 1)) for i in range(8)]
    outlier = te.Observation(60, 240 * 3, "Calc", NOW)              # 12 h logged on a 60 min task
    p = te.build_profile(normal + [outlier], now=NOW)
    naive = math.exp(sum(math.log(min(4, o.actual / o.estimate)) for o in normal + [outlier]) / 9)
    assert p.global_.multiplier < 1.12 < naive
    assert te.calibrate(p, 60, "Calc")["minutes"] <= 68


def test_ratio_is_clamped_even_for_a_single_observation():
    p = te.build_profile([te.Observation(10, 600, "Calc", NOW)], now=NOW)      # 60x
    assert p.global_.multiplier <= math.exp(math.log(4) * 1 / (1 + te.PRIOR_K)) + 1e-5


def test_course_segments_and_explanation():
    data = [obs(1.45, course="Calc") for _ in range(6)] + [obs(0.82, course="History") for _ in range(6)]
    p = te.build_profile(data, now=NOW)
    calc, hist = te.calibrate(p, 60, "calc"), te.calibrate(p, 60, "History")
    assert calc["multiplier"] > 1.2 > 1.0 > 0.92 > hist["multiplier"]
    assert calc["basis"] == "course" and calc["samples"] == 6
    assert calc["text"] == f"Est 60m -> Adjusted {calc['minutes']}m based on your last 6 #calc sessions ({calc['multiplier']:.2f}x)"
    new_course = te.calibrate(p, 60, "Chemistry")
    assert new_course["basis"] in ("size", "global")
    assert abs(new_course["multiplier"] - p.global_.multiplier) < 0.05       # starts at the student's overall pace


def test_size_buckets():
    data = [obs(2.0, est=20, course="Admin") for _ in range(8)] + [obs(1.0, est=120, course="Admin") for _ in range(8)]
    p = te.build_profile(data, now=NOW)
    assert te.size_bucket(20) == "short" and te.size_bucket(45) == "medium" and te.size_bucket(90) == "deep"
    assert te.calibrate(p, 20, "Admin")["multiplier"] > te.calibrate(p, 120, "Admin")["multiplier"]


def test_recent_sessions_weigh_more_than_old_ones():
    data = [obs(2.0, days_ago=300) for _ in range(10)] + [obs(1.0, days_ago=1) for _ in range(10)]
    assert te.build_profile(data, now=NOW).global_.multiplier < 1.2


def test_energy_curve_and_sustainable_load():
    sessions = []
    for d in range(10):
        day = f"2027-02-{10 + d:02d}"
        sessions.append(sess(9, True, 50, 0, day, days_ago=10 - d))                 # mornings: focused
        sessions.append(sess(22, False, 15, 20, day, days_ago=10 - d))              # nights: abandoned, paused
        sessions.append(sess(14, True, 60 + 10 * (d % 3), 5, day, days_ago=10 - d))
    p = te.build_profile([], sessions, now=NOW)
    assert p.energy_at(9) > p.energy_at(14) > p.energy_at(22)
    assert p.energy_at(3) == te.ENERGY_PRIOR                                        # no data -> prior
    rel = p.relative_energy()
    assert rel is not None and rel[9] == 1.0 and rel[22] == 0.0
    assert te.profile_to_dict(p)["best_hours"][0] == 9
    assert 110 <= p.sustainable_daily_minutes <= 130                                 # p75 of 110/120/130 days


def test_lisp_primitives_use_the_profile():
    p = te.build_profile([obs(1.5, course="Calc") for _ in range(12)],
                         [sess(h, h < 12, 50 if h < 12 else 15, 0 if h < 12 else 25, f"2027-02-{10 + i:02d}")
                          for i, h in enumerate([9, 9, 9, 20, 20, 20, 9, 20, 9, 20])],
                         now=NOW)
    profile = te.to_rule_profile(p)
    rule = validate_program("""(defrule deep-when-fresh :soft (task slot user-profile)
        (if (> (calibrated-duration task user-profile) 80)
            (* 40 (- (user-energy-at-hour slot user-profile) 0.5))
            0))""")
    task = Task(1, "Calc PS", "Calc", estimate=60, duration=90)
    morning = (task, Slot(9 * 60, 9 * 60 + 50, 0), State({}), None, Prefs(), Now(0), profile)
    evening = (task, Slot(20 * 60, 20 * 60 + 50, 0), State({}), None, Prefs(), Now(0), profile)
    assert rule.score(morning) > 0 > rule.score(evening)
    assert validate_program("(defrule v :soft (user-profile) (user-velocity user-profile))").score(morning) == pytest.approx(
        p.global_.multiplier, abs=0.01)

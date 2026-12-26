"""Self-calibrating velocity & energy profiler (backend/telemetry_engine.py): Bayesian shrinkage
and recency weighting of the estimate multiplier per course / size bucket, outlier clamping,
zero-sample fallbacks, 24-hour energy curves, sustainable load, the Lisp primitives, and the
Focus cockpit's session credit (time-of-day bucket, clamped minutes, velocity update)."""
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
    assert calc["text"] == "You usually need 1 h 20 min for this, not 1 h (6 focus sessions in calc)."
    assert te.calibrate(te.Profile(), 60, "calc")["text"].startswith("After a few focus sessions")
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
    assert p.energy[9] > p.energy[14] > p.energy[22]
    assert p.energy[3] == te.ENERGY_PRIOR                                        # no data -> prior
    rel = p.relative_energy()
    assert rel is not None and rel[9] == 1.0 and rel[22] == 0.0
    assert max(range(24), key=lambda hour: p.energy[hour]) == 9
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


# ---------------------------------------------------------------------------- focus-session telemetry
def obs_minutes(est, actual, course="Calc", days_ago=1):
    return te.Observation(est, actual, course, NOW - timedelta(days=days_ago))


def test_time_of_day_buckets():
    assert [te.time_of_day_bucket(h) for h in (2, 6, 11, 12, 16, 17, 21, 22, 23)] == \
        ["night", "morning", "morning", "afternoon", "afternoon", "evening", "evening", "night", "night"]


def test_session_credit_is_clamped_before_it_is_logged():
    assert te.credited_minutes(52.4, planned_minutes=50) == 50                 # timed: never past the plan
    assert te.credited_minutes(0.2, planned_minutes=25) == 1
    assert te.credited_minutes(95, calibrated_minutes=60) == 95                 # flowtime within 3x
    assert te.credited_minutes(9 * 60, calibrated_minutes=40) == 180            # forgotten stopwatch: floor cap
    assert te.credited_minutes(9 * 60, calibrated_minutes=100) == 300           # 3x the calibrated time
    assert te.credited_minutes(30 * 60, planned_minutes=None) <= te.SESSION_CAP_MINUTES


def test_logged_sessions_move_the_velocity_multiplier():
    history = [obs_minutes(60, 80, days_ago=d) for d in range(1, 5)]
    before = te.calibrate(te.build_profile(history, now=NOW), 60, "Calc")
    after = te.calibrate(te.build_profile(history + [obs_minutes(60, 110), obs_minutes(60, 105)], now=NOW), 60, "Calc")
    assert before["basis"] == after["basis"] == "course"
    assert after["multiplier"] > before["multiplier"] > 1.0          # slower sessions -> slower calibration
    assert after["samples"] == before["samples"] + 2


def test_one_forgotten_timer_never_ruins_the_profile():
    history = [obs_minutes(60, 90, days_ago=d) for d in range(1, 7)]
    clean = te.calibrate(te.build_profile(history, now=NOW), 60, "Calc")["multiplier"]
    forgotten = te.credited_minutes(11 * 60, calibrated_minutes=90)             # clamped at log time...
    polluted = te.calibrate(te.build_profile(history + [obs_minutes(30, forgotten)], now=NOW), 60, "Calc")["multiplier"]
    assert polluted < clean * 1.15                                              # ...and winsorized in the profile
    unclamped = te.calibrate(te.build_profile(history + [obs_minutes(30, 11 * 60)], now=NOW), 60, "Calc")["multiplier"]
    assert unclamped < clean * 1.15                                             # even without the session clamp


# ---------------------------------------------------------------------------- boundaries + fallbacks
@pytest.mark.parametrize("hour, bucket", [(h, "night") for h in (22, 23, 0, 1, 2, 3, 4)]
                         + [(h, "morning") for h in range(5, 12)] + [(h, "afternoon") for h in range(12, 17)]
                         + [(h, "evening") for h in range(17, 22)])
def test_every_hour_of_the_day_has_exactly_one_bucket(hour, bucket):
    assert te.time_of_day_bucket(hour) == bucket


@pytest.mark.parametrize("args, credited", [
    ((0,), 1), ((-5,), 1), ((0.4, 25), 1), ((60, None, None), 60), ((10, 0), 10),
    ((10, -5), 1),                                  # regression: a negative plan used to credit -5 minutes
    ((10_000, None, None), te.FLOW_CAP_FLOOR), ((10_000, 5000), te.SESSION_CAP_MINUTES)])
def test_credited_minutes_is_always_between_one_minute_and_the_caps(args, credited):
    assert te.credited_minutes(*args) == credited


def test_zero_sample_fallbacks_reach_the_global_multiplier_then_one():
    p = te.build_profile([obs(1.5, course="Calc") for _ in range(6)], now=NOW)
    unseen = te.calibrate(p, 45, "Underwater basket weaving")
    assert unseen["basis"] in ("size", "global") and unseen["multiplier"] > 1.0     # the student's overall pace
    empty = te.calibrate(te.build_profile([], now=NOW), 45, "Calc")
    assert (empty["multiplier"], empty["basis"], empty["minutes"]) == (1.0, "none", 45)


def test_energy_curve_has_24_hours_and_prior_where_there_is_no_evidence():
    p = te.build_profile([], [sess(9, True, 50, 0, "2027-02-27", days_ago=2) for _ in range(6)], now=NOW)
    curve = [p.energy[h] for h in range(24)]
    assert len(curve) == 24 and all(0.0 <= e <= 1.0 for e in curve)
    assert curve[3] == te.ENERGY_PRIOR and curve[9] > te.ENERGY_PRIOR


def test_a_student_who_is_equally_good_all_day_has_no_energy_curve():
    """A flat line would otherwise be stretched into "best" and "worst" hours by dividing by nothing."""
    always = te.build_profile([], [sess(h) for h in range(24)], now=NOW)
    assert len(set(always.energy)) == 1 and always.energy_sessions == 24 and always.relative_energy() is None
    mornings = te.build_profile([], [sess(9) for _ in range(24)], now=NOW).relative_energy()
    assert mornings[9] == 1.0 and set(mornings) == {0.0, 1.0}


def test_a_session_without_any_time_says_nothing_about_the_hour():
    empty = te.build_profile([], [sess(9, active=0, paused=0)] * 8, now=NOW)
    assert empty.energy_samples == [0] * 24 and empty.relative_energy() is None


def test_old_evidence_counts_for_much_less_than_fresh_evidence():
    """45-day half-life: 20 sessions from 7 months ago barely move the estimate; the same 20 from
    yesterday dominate it. (LOOKBACK_DAYS is applied when sessions are loaded from PostgreSQL.)"""
    old = te.build_profile([obs(3.0, days_ago=210) for _ in range(20)], now=NOW).global_.multiplier
    fresh = te.build_profile([obs(3.0, days_ago=1) for _ in range(20)], now=NOW).global_.multiplier
    assert 1.0 < old < 1.4 < 2.4 < fresh <= te.MULTIPLIER_BOUNDS[1]       # capped at 2.5x


def test_multipliers_respect_their_bounds_for_absurd_ratios():
    lo, hi = te.MULTIPLIER_BOUNDS
    fast = te.build_profile([te.Observation(600, 1, "Calc", NOW - timedelta(days=1)) for _ in range(50)], now=NOW)
    slow = te.build_profile([te.Observation(1, 600, "Calc", NOW - timedelta(days=1)) for _ in range(50)], now=NOW)
    assert lo <= fast.global_.multiplier <= slow.global_.multiplier <= hi

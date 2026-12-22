"""Property-based invariants of the pure engines: FSRS memory updates, the telemetry profiler,
session credit, grace-day streaks, the 12-week heatmap, DAG cycle breaking, chat-history
trimming and the drift detector."""
from datetime import date, datetime, timedelta, timezone

from hypothesis import given
from hypothesis import strategies as st

import ai
import analytics_engine as ae
import focus_drift as fd
import fsrs_scheduler as fs
import telemetry_engine as te
from task_dag import break_cycles, validate_dag

T0 = datetime(2027, 1, 4, 9, tzinfo=timezone.utc)
TODAY = date(2027, 3, 10)


@given(st.lists(st.tuples(st.sampled_from(["again", "hard", "good", "easy", 1, 2, 3, 4]), st.floats(-2, 3)),
                min_size=1, max_size=25),
       st.floats(0.0, 1.5))
def test_fsrs_state_stays_valid_for_any_review_history(history, retention):
    state, now = fs.MemoryState(), T0
    lapses = 0
    for rating, lateness in history:
        state, _r, days, nxt = fs.review(state, rating, now, retention)
        lapses += fs.parse_rating(rating) == 1 and state.reps > 1
        assert state.stability >= fs.MIN_STABILITY and 1.0 <= state.difficulty <= 10.0
        assert 0 < days <= fs.MAX_INTERVAL_DAYS and nxt > now
        assert 0.0 <= fs.retrievability(max(0.0, lateness), state.stability) <= 1.0
        now = nxt + timedelta(days=max(-0.9 * days, lateness))          # reviewed early, on time or late
    assert state.reps == len(history) and state.lapses <= len(history)


@given(st.lists(st.tuples(st.integers(1, 600), st.integers(1, 3000), st.sampled_from(["Calc", "History", "Bio", ""]),
                          st.integers(0, 400)), max_size=40),
       st.integers(1, 600), st.sampled_from(["Calc", "Physics", ""]))
def test_velocity_multipliers_stay_inside_their_bounds_and_calibration_is_positive(rows, estimate, course):
    observations = [te.Observation(est, actual, c, T0 - timedelta(days=age)) for est, actual, c, age in rows]
    profile = te.build_profile(observations, now=T0)
    lo, hi = te.MULTIPLIER_BOUNDS
    for seg in [profile.global_, *profile.course.values(), *profile.size.values()]:
        assert lo <= seg.multiplier <= hi
    cal = te.calibrate(profile, estimate, course)
    assert cal["minutes"] >= 1 and lo <= cal["multiplier"] <= hi and cal["basis"] in ("none", "course", "size", "global")


@given(st.floats(-100, 100_000, allow_nan=False), st.one_of(st.none(), st.integers(-60, 1000)),
       st.one_of(st.none(), st.integers(0, 1000)))
def test_session_credit_is_always_at_least_a_minute_and_within_every_cap(elapsed, planned, calibrated):
    credited = te.credited_minutes(elapsed, planned_minutes=planned, calibrated_minutes=calibrated)
    assert 1 <= credited <= te.SESSION_CAP_MINUTES
    if planned and planned > 0:
        assert credited <= max(1, planned)


@given(st.sets(st.integers(0, 120), max_size=60))
def test_grace_streaks_are_consistent(offsets):
    days = [TODAY - timedelta(days=n) for n in offsets]
    s = ae.grace_streak(days, TODAY)
    assert 0 <= s["current"] <= s["best"]
    assert s["status"] in ("none", "active", "pending", "grace", "broken")
    if not days:
        assert s["status"] == "none" and s["best"] == 0
    longest, run, prev = 0, 0, None                       # a run of studied days with no gap at all
    for d in sorted(days):
        run = run + 1 if prev is not None and (d - prev).days == 1 else 1
        longest, prev = max(longest, run), d
    assert s["best"] >= longest                           # grace days only ever extend a streak


@given(st.dictionaries(st.integers(-90, 10).map(lambda n: TODAY - timedelta(days=n)), st.integers(0, 600), max_size=60),
       st.booleans())
def test_the_heatmap_is_a_well_formed_84_day_grid(minutes_by_day, monday):
    h = ae.heatmap(minutes_by_day, {}, TODAY, week_starts_monday=monday)
    assert len(h["cells"]) == 84 and h["weeks"] == 12
    assert all(0 <= c["level"] <= 4 for c in h["cells"])
    in_grid = {c["date"] for c in h["cells"] if not c["future"]}
    assert h["total_minutes"] == sum(v for d, v in minutes_by_day.items() if d.isoformat() in in_grid)
    assert h["active_days"] == sum(1 for d, v in minutes_by_day.items() if v > 0 and d.isoformat() in in_grid)
    assert date.fromisoformat(h["start"]).weekday() == (0 if monday else 6)


@given(st.lists(st.tuples(st.integers(0, 7), st.integers(0, 9)), max_size=30))
def test_break_cycles_always_leaves_a_dag_built_from_the_input_edges(edges):
    nodes = list(range(8))
    kept, dropped = break_cycles(nodes, edges)
    assert validate_dag(nodes, kept) is not None
    assert set(kept) <= set(edges)
    assert all(d["reason"] in ("cycle", "self_loop", "unknown_reference") for d in dropped)
    assert {tuple(d["edge"]) for d in dropped} | set(kept) == set(edges)                 # every edge kept or explained


@given(st.lists(st.tuples(st.sampled_from(["user", "assistant", "system", "tool"]), st.text(max_size=3000)), max_size=40))
def test_trimmed_history_fits_the_budget_and_keeps_order(turns):
    history = [{"role": r, "content": c} for r, c in turns]
    kept = ai.trim_history([m for m in history if m["role"] in ("user", "assistant") and m["content"].strip()])
    assert sum(ai.estimate_tokens(m["content"]) + ai.MESSAGE_TOKEN_OVERHEAD for m in kept) <= ai.HISTORY_TOKEN_BUDGET
    assert all(m["role"] in ("user", "assistant") for m in kept)
    msgs = ai.build_terra_messages("q", [], history=history)
    assert [m["role"] for m in msgs].count("system") == 1 and msgs[0]["role"] == "system" and msgs[-1]["content"] == "q"


@given(st.integers(-120, 240), st.integers(-60, 240), st.integers(0, 300), st.integers(10, 120), st.booleans())
def test_the_drift_detector_flags_a_collision_if_and_only_if_there_is_one(slot_end_ago, next_in, projected, length, extended):
    """Oracle for the documented rule: the check triggers on +extend or 15 minutes past the slot;
    once triggered the student is assumed to keep going at least DRIFT_MINUTES more; a later
    block or event TODAY that starts before that projected end is the collision."""
    now = datetime(2027, 1, 4, 14, 0, tzinfo=timezone.utc)
    nxt = fd.Upcoming("Next block", now + timedelta(minutes=next_in), now + timedelta(minutes=next_in + length), "block", 2)
    slot_end = now - timedelta(minutes=slot_end_ago)
    d = fd.detect(now, now + timedelta(minutes=projected), [nxt], slot=(slot_end - timedelta(minutes=50), slot_end),
                  planned_end=now + timedelta(minutes=projected // 2) if extended else None, extended=extended,
                  focus_task_id=1, tz=timezone.utc)
    triggered = extended or now - slot_end >= timedelta(minutes=fd.DRIFT_MINUTES)
    effective_end = max(now + timedelta(minutes=projected), now)
    if triggered:
        effective_end = max(effective_end, now + timedelta(minutes=fd.DRIFT_MINUTES))
    collides = triggered and nxt.end > now and nxt.start.date() == now.date() and nxt.start < effective_end
    assert d["triggered"] == triggered and d["drift"] == collides
    if collides:
        assert d["conflict"]["title"] == "Next block" and d["can_shift"] and d["message"]

"""FSRS spaced-repetition engine (backend/fsrs_scheduler.py): retrievability, stability and
difficulty updates, interval growth/contraction, desired retention, bounds and clamps, rating
parsing, due dates, review-id mapping, and the Focus check-in's 1-tap rating previews."""
from datetime import datetime, timedelta, timezone

import pytest

import fsrs_scheduler as fs

T0 = datetime(2027, 1, 4, 9, tzinfo=timezone.utc)


def run(ratings, retention=0.9, on_time=True):
    """Review at each due moment (or 1 day late if not on_time); returns [(state, interval)]."""
    state, now, out = fs.MemoryState(), T0, []
    for r in ratings:
        state, _r, days, nxt = fs.review(state, r, now, retention)
        out.append((state, days))
        now = nxt if on_time else nxt + timedelta(days=1)
    return out


def test_retrievability_definition():
    assert fs.retrievability(10, 10) == pytest.approx(0.9)               # R(S) = 90% by definition
    assert fs.retrievability(0, 5) == 1.0
    assert fs.retrievability(30, 10) < fs.retrievability(10, 10) < fs.retrievability(1, 10)
    assert fs.interval_days(12.0, 0.9) == pytest.approx(12.0)
    assert fs.interval_days(12.0, 0.95) < fs.interval_days(12.0, 0.9) < fs.interval_days(12.0, 0.8)


def test_first_review_stability_is_ordered_by_rating():
    s = [fs.review(fs.MemoryState(), r, T0)[0].stability for r in ("again", "hard", "good", "easy")]
    assert s == sorted(s) and s[0] < 1 < s[3]
    d = [fs.review(fs.MemoryState(), r, T0)[0].difficulty for r in (1, 2, 3, 4)]
    assert d == sorted(d, reverse=True)                                   # Again = hardest


def test_intervals_grow_after_good_reviews():
    intervals = [days for _s, days in run(["good"] * 6)]
    assert all(b > a or b == fs.MAX_INTERVAL_DAYS for a, b in zip(intervals, intervals[1:])), intervals
    assert intervals[3] > 60 and intervals[-1] == fs.MAX_INTERVAL_DAYS      # grows until the one-year cap


def test_easy_grows_faster_than_good_and_hard_slower():
    good = run(["good", "good", "good"])[-1][1]
    easy = run(["good", "good", "easy"])[-1][1]
    hard = run(["good", "good", "hard"])[-1][1]
    assert hard < good < easy


def test_again_contracts_stability_and_counts_a_lapse():
    hist = run(["good", "good", "good", "good", "again"])
    before, after = hist[-2][0], hist[-1][0]
    assert after.stability < before.stability / 3
    assert hist[-1][1] < hist[-2][1]
    assert after.lapses == 1 and after.difficulty > before.difficulty
    recovered = run(["good", "good", "good", "good", "again", "good"])[-1][1]
    assert recovered > hist[-1][1]                                        # then grows again


def test_late_review_is_rewarded_more_when_still_remembered():
    on_time = run(["good", "good", "good"])[-1][0].stability
    late = run(["good", "good", "good"], on_time=False)[-1][0].stability
    assert late > on_time                                                 # lower R at review -> bigger gain


def test_desired_retention_controls_spacing():
    assert run(["good"] * 3, retention=0.95)[-1][1] < run(["good"] * 3, retention=0.85)[-1][1]


def test_difficulty_stays_in_bounds():
    s = run(["again"] * 12)[-1][0]
    e = run(["easy"] * 12)[-1][0]
    assert 1 <= e.difficulty < s.difficulty <= 10


def test_rating_parsing_and_validation():
    assert [fs.parse_rating(x) for x in ("Again", "hard", 3, "4", "nope", 0, None)] == [1, 2, 3, 4, None, None, None]
    with pytest.raises(ValueError):
        fs.review(fs.MemoryState(), "maybe", T0)


def test_due_at_and_memory_unit_hints():
    state = run(["good", "good"])[-1][0]
    assert fs.due_at(state) == pytest.approx(state.last_review + timedelta(days=fs.interval_days(state.stability)),
                                              abs=timedelta(seconds=1))
    assert fs.due_at(fs.MemoryState()) is None
    assert fs.looks_like_memory_unit("Bio midterm unit 3") and fs.looks_like_memory_unit("Spanish vocab", "")
    assert not fs.looks_like_memory_unit("Email advisor")
    assert fs.review_minutes(None, new=True) == 30 and 15 <= fs.review_minutes(5.0) <= 35


def test_review_ids_are_mapped_back_to_real_tasks():
    sid = fs.REVIEW_ID_BASE - 7
    payload = {"options": [{"blocks": [{"task_id": sid, "title": "Review: Bio"}, {"task_id": 3, "title": "Essay"}],
                            "unscheduled": [{"task_id": sid, "minutes": 20}]}]}
    fs.remap_review_ids(payload, {sid: {"task_id": 42, "title": "Bio midterm", "kind": "review"}})
    blocks = payload["options"][0]["blocks"]
    assert blocks[0] == {"task_id": 42, "title": "Review: Bio midterm", "kind": "review"} and blocks[1]["task_id"] == 3
    assert payload["options"][0]["unscheduled"][0]["task_id"] == 42


# ---------------------------------------------------------------------------- Focus check-in previews
def test_rating_previews_are_ordered_and_match_the_saved_review():
    new = fs.MemoryState()
    p = fs.preview_intervals(new, T0)
    assert p["again"]["days"] < p["hard"]["days"] < p["good"]["days"] < p["easy"]["days"]
    _state, _r, days, _at = fs.review(new, "good", T0)
    assert p["good"]["days"] == days
    assert p["good"]["label"].endswith("days") and p["again"]["label"].endswith(("h", "min"))


def test_again_shrinks_the_interval_while_good_and_easy_grow_it():
    state, _r, first, _ = fs.review(fs.MemoryState(), "good", T0)
    later = T0 + timedelta(days=first)
    p = fs.preview_intervals(state, later)
    assert p["again"]["days"] < first < p["good"]["days"] < p["easy"]["days"]
    assert p["hard"]["days"] < p["good"]["days"]


def test_interval_labels():
    assert fs.interval_label(10 / 1440) == "10 min"
    assert fs.interval_label(0.5) == "12 h"
    assert fs.interval_label(1.0) == "1 day"
    assert fs.interval_label(4.2) == "4 days"


# ---------------------------------------------------------------------------- decay, bounds and clamps
def test_retrievability_decays_monotonically_from_one_toward_zero():
    rs = [fs.retrievability(t, 10.0) for t in (0, 0.5, 1, 10, 100, 1e6)]
    assert rs[0] == 1.0 and rs == sorted(rs, reverse=True) and 0 < rs[-1] < 0.01
    assert fs.retrievability(-3, 10.0) == 1.0              # a clock skew never produces R > 1


@pytest.mark.parametrize("stability, retention", [(1e-6, 0.9), (0.01, 0.9), (5.0, 0.5), (5.0, 0.99), (1e9, 0.9)])
def test_intervals_are_positive_and_never_exceed_the_one_year_cap(stability, retention):
    days = fs.interval_days(stability, retention)
    assert 0 < days <= fs.MAX_INTERVAL_DAYS


@pytest.mark.parametrize("retention", [0.0, -1.0, 1.0, 1.5])
def test_out_of_range_desired_retention_is_clamped_not_trusted(retention):
    _s, _r, days, nxt = fs.review(fs.MemoryState(), "good", T0, retention)
    assert 0 < days <= fs.MAX_INTERVAL_DAYS and nxt > T0


def test_again_on_a_first_review_schedules_a_same_day_relearn():
    state, _r, days, nxt = fs.review(fs.MemoryState(), "again", T0)
    assert days < 1 and T0 < nxt < T0 + timedelta(days=1)
    assert state.reps == 1 and state.stability >= fs.MIN_STABILITY


def test_next_review_is_always_in_the_future_and_capped():
    state, now = fs.MemoryState(), T0
    for rating in ["easy"] * 15:
        state, _r, days, nxt = fs.review(state, rating, now)
        assert now < nxt <= now + timedelta(days=fs.MAX_INTERVAL_DAYS)
        now = nxt
    assert days == fs.MAX_INTERVAL_DAYS

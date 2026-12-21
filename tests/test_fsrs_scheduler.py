"""FSRS spaced-repetition engine (backend/fsrs_scheduler.py).

    python -m pytest tests/test_fsrs_scheduler.py -q
"""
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

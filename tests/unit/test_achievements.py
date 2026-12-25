"""Tiered Mastery badges (backend/achievements.py, pure evaluation): every tier unlocks exactly at
its threshold, progress labels and hints, the "next closest" choice, persisted unlocks that
never go away, unseen flags for the unlock toast, and brand-new accounts."""
from datetime import datetime

import pytest

import achievements as ach

TIERS = [(m[0], m[6], m[7]) for m in ach.MASTERY]          # (id, metric, target)


@pytest.mark.parametrize("badge_id, metric, target", TIERS, ids=[t[0] for t in TIERS])
def test_each_tier_unlocks_exactly_at_its_threshold(badge_id, metric, target):
    just_short = {b["id"]: b for b in ach.evaluate({metric: target - 1})["badges"]}[badge_id]
    reached = {b["id"]: b for b in ach.evaluate({metric: target})["badges"]}[badge_id]
    beyond = {b["id"]: b for b in ach.evaluate({metric: target * 10})["badges"]}[badge_id]
    assert not just_short["unlocked"] and just_short["current"] == target - 1 and just_short["hint"]
    assert just_short["progress"] == round((target - 1) / target, 3)
    assert reached["unlocked"] and reached["progress"] == 1.0 and reached["hint"] is None
    assert beyond["current"] == target and beyond["progress_label"].startswith(f"{target} / {target}")


def test_the_catalog_has_twelve_tiered_badges_in_three_categories():
    assert len(ach.MASTERY) == 12 and len(set(ach.MASTERY_IDS)) == 12
    assert {m[2] for m in ach.MASTERY} == {"consistency", "focus", "neuro"}
    streak = sorted((m[4], m[7]) for m in ach.MASTERY if m[3] == "streak")
    assert streak == [(1, 3), (2, 7), (3, 30)]                 # First Flame -> Steady Rhythm -> Unstoppable


@pytest.mark.parametrize("bad", [None, "", "7", -3, 2.9])
def test_garbage_metric_values_never_unlock_or_crash(bad):
    out = ach.evaluate({"best_streak": bad})
    flame = {b["id"]: b for b in out["badges"]}["mastery_first_flame"]
    assert out["total"] == 12 and isinstance(flame["unlocked"], bool)
    assert flame["unlocked"] is (bad == "7")                    # a numeric string still counts as its number


def test_badges_unlock_at_their_thresholds():
    stats = {"best_streak": 7, "longest_session": 75, "flow_sessions": 1, "rules_created": 1, "reviews_done": 9}
    out = ach.evaluate(stats)
    by = {b["id"]: b for b in out["badges"]}
    assert by["mastery_first_flame"]["unlocked"] and by["mastery_steady_rhythm"]["unlocked"]
    assert not by["mastery_unstoppable"]["unlocked"] and by["mastery_unstoppable"]["progress_label"] == "7 / 30 days"
    assert by["mastery_deep_diver"]["unlocked"] and by["mastery_flow_master"]["unlocked"] and by["mastery_rule_architect"]["unlocked"]
    assert by["mastery_memory_keeper"]["current"] == 9 and by["mastery_memory_keeper"]["hint"] == "1 more review after studying for an exam"
    assert out["unlocked"] == 5 and out["total"] == 12
    assert {c["key"]: c["unlocked"] for c in out["categories"]} == {"consistency": 2, "focus": 2, "neuro": 1}


def test_next_closest_badge_is_the_most_achievable():
    out = ach.evaluate({"best_streak": 7, "reviews_done": 9, "early_sessions": 1})
    assert out["next"]["id"] == "mastery_memory_keeper"                  # 9 / 10 beats 7 / 30 and 1 / 3
    tiered = ach.evaluate({"best_streak": 2})
    assert tiered["next"]["id"] == "mastery_first_flame"                 # a higher tier is never "next" first


def test_persisted_badges_stay_unlocked_and_new_ones_are_flagged():
    earned = {"mastery_steady_rhythm": datetime(2027, 2, 1, 12, 0)}
    out = ach.evaluate({"best_streak": 0}, earned, unseen={"mastery_steady_rhythm"})
    by = {b["id"]: b for b in out["badges"]}
    assert by["mastery_steady_rhythm"]["unlocked"] and by["mastery_steady_rhythm"]["progress"] == 1.0
    assert by["mastery_steady_rhythm"]["earned_at"].startswith("2027-02-01")
    assert [b["id"] for b in out["new"]] == ["mastery_steady_rhythm"]


def test_brand_new_account_has_no_badges_and_a_starter_next_step():
    out = ach.evaluate({})
    assert out["unlocked"] == 0 and not out["new"]
    assert out["next"]["id"] == "mastery_flow_master" and out["next"]["hint"] == "One 25+ minute session without pausing"
    assert all(b["hint"] for b in out["badges"])
    everything = ach.evaluate({m[6]: m[7] for m in ach.MASTERY})
    assert everything["unlocked"] == 12 and everything["next"] is None

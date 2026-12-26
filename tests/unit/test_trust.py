"""The one-line reason for a study block (trust.py): which facts it names, in which order and words, and what it takes from
the scheduler's own proof for the blocks of a proposal."""
from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

import mcts_scheduler
import trust
from mcts_scheduler import TaskSpec
from support.samples import RULES, binding

TZ = ZoneInfo("America/New_York")
NOW = datetime(2027, 3, 1, 8, 0, tzinfo=TZ)              # a Monday
START, END = NOW + timedelta(hours=6), NOW + timedelta(hours=7)


def rule(doc="No math after 7 PM.", name="no-late-math"):
    return SimpleNamespace(doc=doc, name=name)


@pytest.mark.parametrize("known, kind, text", [
    ({}, "free", "Fills a free slot"),
    ({"deadline": END + timedelta(minutes=50)}, "deadline", "50 min before it’s due"),
    ({"deadline": END + timedelta(hours=5, minutes=59)}, "deadline", "5 h before it’s due"),
    ({"deadline": END + timedelta(days=1, hours=20, minutes=5)}, "deadline", "1 day 20 h before it’s due"),
    ({"deadline": END}, "deadline", "0 min before it’s due"),
    ({"deadline": END + timedelta(days=3), "best_hours": True}, "peak", "In your best focus hours · 3 days before it’s due"),
    ({"deadline": END - timedelta(minutes=30), "best_hours": True}, "late", "Ends 30 min after the deadline · in your best focus hours"),
    ({"deadline": NOW, "best_hours": True}, "catchup", "Time to catch up on this · in your best focus hours"),
    ({"best_hours": True, "unlocks": ["Essay"]}, "peak", "In your best focus hours · unlocks “Essay”"),
    ({"unlocks": ["Essay", "Talk", "Poster"]}, "unlocks", "Unlocks “Essay” +2"),
    ({"rule": ("breaks", rule()), "deadline": END + timedelta(hours=3)}, "late", "Breaks your rule: No math after 7 PM · 3 h before it’s due"),
    ({"rule": ("keeps", rule()), "best_hours": True}, "rule", "Your rule: No math after 7 PM · in your best focus hours"),
    ({"rule": ("wish", rule("Read in the morning."))}, "rule", "Your wish: Read in the morning"),
    ({"rule": ("wish", rule("Read in the morning.")), "best_hours": True}, "peak", "In your best focus hours · your wish: Read in the morning"),
    ({"rule": ("day", rule("Keep Fridays free.")), "unlocks": ["Essay"]}, "unlocks", "Unlocks “Essay” · your rule: Keep Fridays free"),
    ({"review": True, "deadline": END + timedelta(days=2)}, "memory", "A review before you’d forget it"),
], ids=str)
def test_the_most_telling_facts_come_first(known, kind, text):
    why = trust.reason(START, END, NOW, **known)
    assert (why["kind"], why["text"], why["icon"]) == (kind, text, trust.ICONS[kind])
    assert why["facts"][0] == text.split(" · ")[0] and len(why["facts"]) >= len(text.split(" · "))


def test_the_tooltip_has_every_fact_and_the_line_only_two():
    why = trust.reason(START, END, NOW, deadline=END + timedelta(days=2), best_hours=True, unlocks=["Essay"], rule=("keeps", rule()))
    assert why["facts"] == ["Your rule: No math after 7 PM", "In your best focus hours", "Unlocks “Essay”", "2 days before it’s due"]
    assert why["text"] == "Your rule: No math after 7 PM · 2 days before it’s due"


def test_a_rule_is_quoted_briefly():
    long = trust.rule_words(rule("Never put two different courses\n   right after each other unless one of them is due tomorrow."))
    assert len(long) <= trust.RULE_WORDS and long.startswith("Never put two different courses right after") and long.endswith("…")
    assert trust.rule_words(rule("", "rest-after-exams")) == "rest after exams"


def test_the_best_hours_are_learned_or_else_those_of_the_settings():
    peak = 14 * 60, 16 * 60
    at = lambda h, m=0: NOW.replace(hour=h, minute=m)       # noqa: E731
    assert trust._in_best_hours(at(14), at(15), None, peak) and trust._in_best_hours(at(13, 30), at(14, 30), None, peak)
    assert not trust._in_best_hours(at(13, 15), at(14, 15), None, peak) and not trust._in_best_hours(at(16), at(17), None, peak)
    curve = [0.2] * 24
    curve[8:10] = [0.9, 0.9]
    assert trust._in_best_hours(at(8), at(9), curve, peak) and not trust._in_best_hours(at(14), at(15), curve, peak)
    assert not trust._in_best_hours(at(23, 50), NOW + timedelta(hours=17), curve, peak)            # past midnight


# --------------------------------------------------------------------------- proposals
def plan(scheduler_config, tasks, *codes, **cfg):
    config = scheduler_config(NOW, peak_start=8 * 60, peak_end=10 * 60, iterations=300, **cfg)
    bindings = [binding(code, rid=i) for i, code in enumerate(codes)]
    result = mcts_scheduler.optimize(tasks, [], config, rules=bindings)
    return trust.explain_option(result.options[0], tasks, config, bindings, result.symbolic), config


def test_a_proposal_gives_the_reasons_of_the_scheduler(scheduler_config):
    due = NOW + timedelta(days=3)
    tasks = [TaskSpec(1, "Proof", 60, due, course="Math"), TaskSpec(2, "Essay", 60, due, depends_on=(1,)),
             TaskSpec(3, "Review: Atoms", 20, due, release=NOW)]
    option, _cfg = plan(scheduler_config, tasks, RULES["no_morning_math"])
    why = {b["task_id"]: b["why"] for b in option["blocks"]}
    assert why[1]["facts"][0] == "Your rule: No math before noon" and "Unlocks “Essay”" in why[1]["facts"]
    assert not any("rule" in fact for fact in why[2]["facts"])                  # it is about math only
    assert why[3]["kind"] == "memory"


def test_a_wish_that_was_granted_is_named_and_one_that_was_not_is_not(scheduler_config):
    task = [TaskSpec(1, "Essay", 60, NOW + timedelta(days=2))]
    early = '(defrule early :soft "Start early." (slot) (if (< (slot-hour slot) 12) 60 0))'
    never = '(defrule never :soft "Study at midnight." (slot) (if (< (slot-hour slot) 1) 60 0))'
    option, _cfg = plan(scheduler_config, task, early, never)
    facts = [fact for b in option["blocks"] for fact in b["why"]["facts"]]
    assert "Your wish: Start early" in facts and not any("midnight" in fact for fact in facts)


def test_a_rule_about_a_day_is_no_reason_for_a_block_on_another_one(scheduler_config):
    """The proof says which times a rule ruled out for a task, not for which day. "Keep Mondays free" doesn't explain a Tuesday."""
    option, _cfg = plan(scheduler_config, [TaskSpec(1, "Essay", 60, NOW + timedelta(days=3))],
                        '(defrule mondays-off :hard "Keep Mondays free." (slot) (not (eq (slot-day-of-week slot) :mon)))')
    assert option["blocks"] and not any("Monday" in fact for b in option["blocks"] for fact in b["why"]["facts"])


def test_the_rules_at_work_are_named_by_their_words_and_the_busiest_comes_first():
    no_math, fridays = binding(RULES["no_morning_math"], rid=1), binding('(defrule fridays-off :hard (slot) (not (eq (slot-day-of-week slot) :fri)))', rid=2)
    def cut(rule, task, times):
        return {"rule": rule.name, "task": task, "task_id": 1, "pruned_candidates": times, "message": "Blocked by rule `x`: slot-hour 9.0 < 12.0"}
    trace = [cut(fridays, "Essay", 30), cut(no_math, "Proof", 25), cut(no_math, "Problem set", 20)]
    assert trust.rules_at_work({"trace": trace}, [no_math, fridays]) == [
        {"words": "No math before noon", "times": 45, "tasks": ["Proof", "Problem set"]}, {"words": "fridays off", "times": 30, "tasks": ["Essay"]}]
    assert trust.rules_at_work(None, [no_math]) == [] and trust.rules_at_work({"trace": trace}, []) == []        # (one deleted meanwhile)


def test_the_highlights_are_what_a_plan_changes(scheduler_config):
    tasks = [TaskSpec(i, f"Task {i}", 50, NOW + timedelta(days=4)) for i in range(1, 6)]
    option, cfg = plan(scheduler_config, tasks)
    blocks = sorted(option["blocks"], key=lambda b: b["start_utc"])
    spans = [(b["task_id"], datetime.fromisoformat(b["start"]), datetime.fromisoformat(b["end"])) for b in blocks]
    shown = trust.highlights(option, spans[:2], cfg)                            # the first two are in the calendar already
    assert [h["title"] for h in shown] == [b["title"] for b in blocks[2:2 + trust.HIGHLIGHTS]]
    assert all(h["why"]["text"] and h["when"] for h in shown)
    assert [h["title"] for h in trust.highlights(option, spans, cfg)] == [b["title"] for b in blocks[:trust.HIGHLIGHTS]]       # nothing changes

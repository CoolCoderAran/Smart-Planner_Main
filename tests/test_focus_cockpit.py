"""Focus Mode Execution Cockpit: session telemetry + velocity update (with outlier clamping), FSRS
rating previews, and overrun drift detection with a non-destructive Minimal Churn shift.

    python -m pytest tests/test_focus_cockpit.py -q
"""
import copy
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import crisis_recovery as cr
import focus_drift as fd
import fsrs_scheduler as fsrs
import mcts_scheduler as m
import telemetry_engine as te
from lisp_engine import RuleBinding, validate_program

TZ = ZoneInfo("America/New_York")
NOW = datetime(2027, 1, 4, 14, 0, tzinfo=TZ)      # Monday 2 PM


# ---------------------------------------------------------------------------- telemetry
def obs(est, actual, course="Calc", days_ago=1):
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
    history = [obs(60, 80, days_ago=d) for d in range(1, 5)]
    before = te.calibrate(te.build_profile(history, now=NOW), 60, "Calc")
    after = te.calibrate(te.build_profile(history + [obs(60, 110), obs(60, 105)], now=NOW), 60, "Calc")
    assert before["basis"] == after["basis"] == "course"
    assert after["multiplier"] > before["multiplier"] > 1.0          # slower sessions -> slower calibration
    assert after["samples"] == before["samples"] + 2


def test_one_forgotten_timer_never_ruins_the_profile():
    history = [obs(60, 90, days_ago=d) for d in range(1, 7)]
    clean = te.calibrate(te.build_profile(history, now=NOW), 60, "Calc")["multiplier"]
    forgotten = te.credited_minutes(11 * 60, calibrated_minutes=90)             # clamped at log time...
    polluted = te.calibrate(te.build_profile(history + [obs(30, forgotten)], now=NOW), 60, "Calc")["multiplier"]
    assert polluted < clean * 1.15                                              # ...and winsorized in the profile
    unclamped = te.calibrate(te.build_profile(history + [obs(30, 11 * 60)], now=NOW), 60, "Calc")["multiplier"]
    assert unclamped < clean * 1.15                                             # even without the session clamp


# ---------------------------------------------------------------------------- FSRS
def test_rating_previews_are_ordered_and_match_the_saved_review():
    new = fsrs.MemoryState()
    p = fsrs.preview_intervals(new, NOW)
    assert p["again"]["days"] < p["hard"]["days"] < p["good"]["days"] < p["easy"]["days"]
    _state, _r, days, _at = fsrs.review(new, "good", NOW)
    assert p["good"]["days"] == days
    assert p["good"]["label"].endswith("days") and p["again"]["label"].endswith(("h", "min"))


def test_again_shrinks_the_interval_while_good_and_easy_grow_it():
    state, _r, first, _ = fsrs.review(fsrs.MemoryState(), "good", NOW)
    later = NOW + timedelta(days=first)
    p = fsrs.preview_intervals(state, later)
    assert p["again"]["days"] < first < p["good"]["days"] < p["easy"]["days"]
    assert p["hard"]["days"] < p["good"]["days"]


def test_interval_labels():
    assert fsrs.interval_label(10 / 1440) == "10 min"
    assert fsrs.interval_label(0.5) == "12 h"
    assert fsrs.interval_label(1.0) == "1 day"
    assert fsrs.interval_label(4.2) == "4 days"


# ---------------------------------------------------------------------------- drift
def block(title, start, minutes, task_id):
    return fd.Upcoming(title, start, start + timedelta(minutes=minutes), "block", task_id)


def test_drift_fires_15_minutes_past_the_slot_and_names_the_collision():
    slot = (NOW - timedelta(minutes=70), NOW - timedelta(minutes=20))           # slot ended 20 min ago
    nxt = block("Chem Reading", NOW + timedelta(minutes=10), 50, 2)
    d = fd.detect(NOW, NOW + timedelta(minutes=25), [nxt], slot=slot, focus_task_id=1, tz=TZ)
    assert d["drift"] and d["triggered"] and d["reason"] == "overrun" and d["overrun_minutes"] == 20
    assert d["can_shift"] and d["conflict"]["title"] == "Chem Reading" and d["conflict"]["kind"] == "block"
    assert d["message"] == "Overruns your 2:10 PM Chem Reading. Shift the rest of today?"


def test_no_drift_inside_the_grace_period_or_without_a_collision():
    slot = (NOW - timedelta(minutes=55), NOW - timedelta(minutes=5))
    nxt = block("Chem Reading", NOW + timedelta(minutes=10), 50, 2)
    assert not fd.detect(NOW, NOW + timedelta(minutes=20), [nxt], slot=slot, tz=TZ)["drift"]
    late = (NOW - timedelta(minutes=80), NOW - timedelta(minutes=30))
    later = block("Chem Reading", NOW + timedelta(minutes=40), 50, 2)
    free = fd.detect(NOW, NOW + timedelta(minutes=5), [later], slot=late, tz=TZ)
    assert free["triggered"] and not free["drift"] and free["conflict"] is None     # ends before the next block
    # Timer already ran out but the student is still going: the next 15 minutes count.
    assert fd.detect(NOW, NOW, [nxt], slot=late, tz=TZ)["drift"]
    tomorrow = block("Chem Reading", NOW + timedelta(days=1), 50, 2)
    assert not fd.detect(NOW, NOW + timedelta(hours=3), [tomorrow], slot=late, tz=TZ)["drift"]


def test_extend_triggers_the_check_and_ignores_the_tasks_own_blocks():
    own = block("Calc PS", NOW + timedelta(minutes=5), 50, 1)
    lecture = fd.Upcoming("Lecture", NOW + timedelta(minutes=20), NOW + timedelta(minutes=80), "event")
    d = fd.detect(NOW, NOW + timedelta(minutes=30), [own, lecture], planned_end=NOW + timedelta(minutes=15),
                  extended=True, focus_task_id=1, tz=TZ)
    assert d["drift"] and d["reason"] == "extended" and d["conflict"]["title"] == "Lecture"
    assert not d["can_shift"]                       # only the session's own block is movable today
    assert d["message"] == "Runs into Lecture at 2:20 PM."


def cfg(**kw):
    base = dict(tz=TZ, now=NOW, horizon_days=3, work_start=9 * 60, work_end=21 * 60, max_daily_minutes=300,
                iterations=200, time_budget_ms=4000, seed=5, lead_minutes=0)
    base.update(kw)
    return m.SchedulerConfig(**base)


def day_plan():
    tasks = [m.TaskSpec(1, "Calc PS", 100, deadline=NOW + timedelta(days=2), priority=1, course="Calc"),
             m.TaskSpec(2, "Chem Reading", 50, deadline=NOW + timedelta(days=2), priority=2, course="Chem"),
             m.TaskSpec(3, "History essay", 100, deadline=NOW + timedelta(days=3), priority=2, course="History")]
    events = [m.CalendarEvent(id=50, title="Lecture", start=NOW.replace(hour=17), end=NOW.replace(hour=18))]
    existing = [(2, NOW + timedelta(minutes=15), NOW + timedelta(minutes=65)),            # 2:15 Chem (collides)
                (3, NOW.replace(hour=18, minute=30), NOW.replace(hour=19, minute=20)),
                (3, (NOW + timedelta(days=1)).replace(hour=10), (NOW + timedelta(days=1)).replace(hour=10, minute=50))]
    for tid, s, e in existing:
        events.append(m.CalendarEvent(id=100 + len(events), title="Study", start=s, end=e, is_study_block=True, task_id=tid))
    return tasks, events, existing


def test_shift_is_a_valid_non_destructive_minimal_churn_plan():
    tasks, events, existing = day_plan()
    snapshot = copy.deepcopy((tasks, events, existing))
    busy_until = NOW + timedelta(minutes=45)
    plan = fd.plan_shift(tasks, events, existing, cfg(), busy_until=busy_until, focus_task_id=1, session_minutes=60)
    assert (tasks, events, existing) == snapshot                      # inputs untouched: nothing is written here
    option = plan["option"]
    assert option["label"] == "Focus overrun shift" and option["key"] == "rescue_minimal_churn"
    for b in option["blocks"]:                                        # nothing during the rest of the session
        assert datetime.fromisoformat(b["start"]) >= busy_until
    assert cr.validate_plan(option, tasks, events, cfg()) == []       # prerequisites, calendar, no past blocks
    assert [x["title"] for x in plan["moved"]] == ["Chem Reading"]    # only the collision moves...
    assert plan["kept"] == 2                                          # ...the rest of the week stays put
    chem = [b for b in option["blocks"] if b["task_id"] == 2]
    assert chem and datetime.fromisoformat(chem[0]["start"]) >= busy_until
    calc = sum(b["minutes"] for b in option["blocks"] if b["task_id"] == 1)
    assert calc <= 50                                                  # the running session's work is credited


def test_shift_respects_active_hard_lisp_rules():
    tasks, events, existing = day_plan()
    hard = validate_program('(defrule no-chem-today :hard (task slot) '
                            '(not (and (string-equal (task-course task) "Chem") (< (slot-days-from-today slot) 1))))')
    rules = [RuleBinding(9, "no-chem-today", "hard", 0, hard)]
    plan = fd.plan_shift(tasks, events, existing, cfg(), busy_until=NOW + timedelta(minutes=45),
                         focus_task_id=1, session_minutes=60, rules=rules)
    chem = [b for b in plan["option"]["blocks"] if b["task_id"] == 2]
    assert chem and all(b["date"] != NOW.date().isoformat() for b in chem)
    assert plan["symbolic"] is not None

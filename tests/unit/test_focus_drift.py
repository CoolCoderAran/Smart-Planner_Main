"""Focus Mode drift: overrun detection (15 minutes past the MCTS slot, or an explicit +15m extend)
that names the collision, and the non-destructive Minimal Churn shift of the rest of today
(valid plan, nothing written, hard Lisp rules still hold). Telemetry and FSRS parts of the
cockpit live in test_telemetry_engine.py and test_fsrs_scheduler.py."""
import copy
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import focus_cockpit
import focus_drift as fd
import mcts_scheduler as m
from lisp_engine import RuleBinding, validate_program
from support.plans import validate_plan

TZ = ZoneInfo("America/New_York")
NOW = datetime(2027, 1, 4, 14, 0, tzinfo=TZ)      # Monday 2 PM


# ---------------------------------------------------------------------------- drift
def block(title, start, minutes, task_id):
    return fd.Upcoming(title, start, start + timedelta(minutes=minutes), "block", task_id)


def test_the_queue_has_every_open_task_once():
    """The essay is planned twice today, and the lab was finished in the meantime."""
    now, day = datetime(2027, 1, 4, 9, 0, tzinfo=TZ), datetime(2027, 1, 4, tzinfo=TZ)
    tasks = {i: {"id": i, "title": title, "subject": "", "estimated_minutes": 50, "due_date": None, "due_time": None, "priority": 2, "parent_id": None}
             for i, title in ((1, "Essay"), (2, "Reading"), (3, "Problems"))}
    blocks = [(task, day + timedelta(hours=hour), day + timedelta(hours=hour + 1)) for task, hour in ((1, 9), (7, 10), (1, 11), (2, 13))]
    queue = focus_cockpit.next_up(tasks, blocks, TZ, now)
    assert [(q["task_id"], q["source"], q["live"]) for q in queue] == [(1, "mcts", True), (2, "mcts", False), (3, "planner", False)]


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
    later = block("Chem Reading", NOW + timedelta(minutes=100), 50, 2)
    d = fd.detect(NOW, NOW + timedelta(minutes=30), [own, lecture, later], extended=True, focus_task_id=1, tz=TZ)
    assert d["can_shift"] and d["message"] == "Runs into Lecture at 2:20 PM. Shift the rest of today’s study blocks?"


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
    assert validate_plan(option, tasks, events, cfg()) == []       # prerequisites, calendar, no past blocks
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

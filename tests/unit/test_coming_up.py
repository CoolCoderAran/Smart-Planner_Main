"""What's coming up on Analytics (analytics_engine.coming_up): what is due, how long it still takes, and whether that is planned in time."""
from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

import analytics_engine as ae

NY = ZoneInfo("America/New_York")


def spec(tid, minutes, deadline=None):
    return SimpleNamespace(id=tid, remaining_minutes=minutes, deadline=deadline)


def at(day, hour, minute=0):
    return datetime(2027, 3, day, hour, minute, tzinfo=NY)


def block(tid, day, hour, minutes):
    return tid, at(day, hour), at(day, hour) + timedelta(minutes=minutes)


def ahead(tasks, specs, blocks=(), parents=None, **options):
    """On Monday, March 1, 2027 at noon, with a daily limit of 4 hours."""
    return ae.coming_up(specs, blocks, tasks, lambda tid: (parents or {}).get(tid, tid), at(1, 12), 240, **options)


def test_work_is_planned_in_time_or_too_late_or_not_at_all():
    due = at(3, 17)
    tasks = [ae.Task(n, name, "bio", 60, due) for n, name in enumerate(("ready", "late", "open", "partly", "nearly"), 1)]
    a = ahead(tasks, [spec(n, 60, due) for n in range(1, 6)],
              [block(1, 2, 9, 60), block(2, 4, 9, 60), block(4, 2, 11, 25), block(4, 3, 18, 20), block(5, 2, 14, 51)])
    assert [(t["title"], t["unplanned_minutes"], t["late_minutes"]) for t in a["tasks"]] == [
        ("ready", 0, 0), ("late", 0, 60), ("open", 60, 0), ("partly", 15, 20), ("nearly", 0, 0)]             # nine minutes are no block of their own
    assert (a["due"], a["needed_minutes"], a["unplanned_minutes"], a["late_minutes"], a["limit_minutes"]) == (5, 300, 75, 80, 240)
    assert [d["planned_minutes"] for d in a["days"]] == [0, 136, 20, 60, 0, 0, 0] and [len(d["due"]) for d in a["days"]] == [0, 0, 5, 0, 0, 0, 0]
    assert [d["label"] for d in a["days"]] == ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def test_steps_count_for_their_task_and_others_are_left_out():
    project, done = ae.Task(1, "Project", "bio", 90), ae.Task(2, "Done", "bio", 30, at(3, 9), completed_at=at(1, 9))
    a = ahead([project, done], [spec(11, 40, at(4, 17)), spec(12, 50, at(3, 17)), spec(2, 30, at(3, 9)), spec(-7, 15, at(2, 9)), spec(99, 30, at(2, 9))],
              [block(11, 2, 9, 40), block(99, 2, 10, 30)], parents={11: 1, 12: 1})
    assert a["tasks"] == [{"id": 1, "title": "Project", "due_label": "Due Wed 5:00 PM", "needed_minutes": 90, "unplanned_minutes": 50, "late_minutes": 0}]
    assert a["days"][1]["planned_minutes"] == 40                                                             # not the block of another course


def test_what_is_due_later_shows_only_if_nothing_is_due_this_week():
    soon, later, undated, over = (ae.Task(n, str(n), "bio", 30, due) for n, due in enumerate((at(7, 23, 59), at(8, 0), None, at(1, 9)), 1))
    both = ahead([soon, later, undated, over], [spec(n, 30, due) for n, due in ((1, at(7, 23, 59)), (2, at(8, 0)), (3, None), (4, at(1, 9)))])
    assert both["this_week"] and [t["id"] for t in both["tasks"]] == [1] and both["undated"] == 1
    alone = ahead([later, undated], [spec(2, 30, at(8, 0)), spec(3, 30)])
    assert not alone["this_week"] and [t["id"] for t in alone["tasks"]] == [2]
    many = ahead([ae.Task(n, str(n), "bio", 30, at(2, n)) for n in range(1, 10)], [spec(n, 30, at(2, n)) for n in range(1, 10)])
    assert many["due"] == 9 and [t["id"] for t in many["tasks"]] == [1, 2, 3, 4, 5, 6] and many["needed_minutes"] == 270


@pytest.mark.parametrize("due, use_24h, label", [
    (at(1, 17), False, "Due today 5:00 PM"), (at(2, 17), True, "Due tomorrow 17:00"), (at(2, 23, 59), False, "Due tomorrow"), (at(4, 9), False, "Due Thu 9:00 AM"),
    (at(20, 9), False, "Due Mar 20, 9:00 AM"), (at(20, 23, 59), False, "Due Mar 20")])
def test_a_due_date_reads_like_a_sentence(due, use_24h, label):
    assert ahead([ae.Task(1, "x", "bio", 30, due)], [spec(1, 30, due)], use_24h=use_24h)["tasks"][0]["due_label"] == label

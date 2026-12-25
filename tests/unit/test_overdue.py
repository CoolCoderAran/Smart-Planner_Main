"""Which late tasks are shown and which wait behind one calm line (overdue.py)."""
from datetime import date, timedelta

import pytest

import overdue

TODAY = date(2027, 3, 17)          # a Wednesday


def late(*days, **more):
    """Open tasks 1, 2, 3… that were due so many days ago (None: no date)."""
    return [{"id": i, "completed": False, "due_date": "" if d is None else (TODAY - timedelta(days=d)).isoformat(), **more}
            for i, d in enumerate(days, 1)]


@pytest.mark.parametrize("days_late, shown, waiting", [
    ((), [], []),
    ((1,), [1], []), ((2,), [1], []), ((3,), [], [1]), ((400,), [], [1]),           # after two days it waits
    ((1, 2, 1), [1, 2, 3], []), ((1, 1, 1, 1), [], [1, 2, 3, 4]),                   # more than three fresh ones wait, too
    ((9, 1, 5, 2), [2, 4], [1, 3]), ((9, 1, 1, 1, 1), [], [1, 2, 3, 4, 5]),
    ((0, -1, None), [], []),                                                       # due today, tomorrow, never: not late
])
def test_only_a_few_fresh_ones_are_shown(days_late, shown, waiting):
    assert overdue.split(late(*days_late), TODAY) == (shown, waiting)


def test_a_task_that_is_done_or_planned_does_not_wait():
    assert overdue.split(late(5, 5, completed=True), TODAY) == ([], [])
    assert overdue.split(late(5, 5, 1, 1, 1, 1), TODAY, planned={1, 3}) == ([4, 5, 6], [2])         # what is planned doesn't make a wall


def test_the_order_of_the_list_is_kept():
    tasks = late(5, 9, 4)[::-1]
    assert overdue.split(tasks, TODAY)[1] == [3, 2, 1]


@pytest.mark.parametrize("due, words", [(date(2027, 3, 16), "yesterday"), (date(2027, 3, 15), "Monday"), (date(2027, 3, 11), "Thursday"),
                                        (date(2027, 3, 10), "Mar 10"), (date(2027, 3, 1), "Mar 1"), (date(2026, 12, 3), "Dec 3, 2026")])
def test_when_it_was_due_in_plain_words(due, words):
    assert overdue.was_due(due, TODAY) == words

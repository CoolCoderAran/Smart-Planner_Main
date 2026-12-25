"""The arithmetic of the Weekly Reset: which week it looks back at, and where an unfinished task moves to."""
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from hypothesis import given
from hypothesis import strategies as st

import weekly_reset
from scheduling_data import task_deadline

NY = ZoneInfo("America/New_York")
WEDNESDAY = date(2027, 3, 17)
NOON = datetime(2027, 3, 17, 12, 0, tzinfo=NY)


@pytest.mark.parametrize("day, starts_on, first", [
    (WEDNESDAY, "sunday", date(2027, 3, 14)), (WEDNESDAY, "monday", date(2027, 3, 15)),
    (date(2027, 3, 14), "sunday", date(2027, 3, 14)), (date(2027, 3, 14), "monday", date(2027, 3, 8)),      # a Sunday
    (date(2027, 3, 15), "sunday", date(2027, 3, 14)), (date(2027, 3, 15), "monday", date(2027, 3, 15)),     # a Monday
    (date(2027, 1, 1), "monday", date(2026, 12, 28)), (date(2028, 3, 1), "sunday", date(2028, 2, 27)),
])
def test_a_week_starts_on_the_day_the_student_chose(day, starts_on, first):
    assert weekly_reset.week_start(day, starts_on) == first
    assert weekly_reset.last_week(day, starts_on) == (first - timedelta(days=7), first)


@pytest.mark.parametrize("due, at, moves_to", [
    (date(2027, 3, 11), "17:00", date(2027, 3, 18)),        # last Thursday -> tomorrow, Thursday
    (date(2027, 3, 9), "17:00", date(2027, 3, 23)),         # last Tuesday -> next Tuesday: this week's is over
    (date(2027, 3, 10), "17:00", date(2027, 3, 17)),        # last Wednesday, 5 PM -> today, 5 PM
    (date(2027, 3, 10), "09:00", date(2027, 3, 24)),        # last Wednesday, 9 AM -> that has passed today
    (date(2027, 3, 10), None, date(2027, 3, 17)), (date(2027, 3, 10), "23:59", date(2027, 3, 17)),
    (date(2026, 11, 6), "08:00", date(2027, 3, 19)),        # an old one: just as far
])
def test_a_task_moves_to_the_next_time_its_weekday_comes_round(due, at, moves_to):
    assert weekly_reset.next_time(due, at, None, NOON) == moves_to


@pytest.mark.parametrize("recurrence, at, moves_to", [
    ("daily", "17:00", date(2027, 3, 17)), ("daily", "09:00", date(2027, 3, 18)),
    ("weekly:mon,fri", "09:00", date(2027, 3, 19)), ("weekly:wed", "09:00", date(2027, 3, 24)), ("weekly:wed", "17:00", date(2027, 3, 17)),
])
def test_a_task_that_repeats_takes_its_next_turn(recurrence, at, moves_to):
    assert weekly_reset.next_time(date(2027, 3, 8), at, recurrence, NOON) == moves_to


@given(now=st.datetimes(datetime(2026, 1, 1), datetime(2030, 1, 1)), back=st.integers(1, 800), at=st.times().map(lambda t: t.strftime("%H:%M")),
       zone=st.sampled_from(["America/New_York", "Asia/Kolkata", "Pacific/Kiritimati", "America/Sao_Paulo", "UTC"]))
def test_nothing_lands_in_the_past_or_more_than_a_week_away(now, back, at, zone):
    now = now.replace(tzinfo=ZoneInfo(zone))
    due = now.date() - timedelta(days=back)
    moved = weekly_reset.next_time(due, at, None, now)
    assert moved.weekday() == due.weekday()
    assert now < task_deadline(moved, at, now.tzinfo) and (moved - now.date()).days <= 7


@given(st.lists(st.integers(1, 60), min_size=7, max_size=30))
def test_a_week_that_was_spread_out_stays_spread_out(days_ago):
    """Tasks of different weekdays never end up on the same day."""
    moved = {}
    for back in days_ago:
        due = WEDNESDAY - timedelta(days=back)
        moved.setdefault(weekly_reset.next_time(due, "17:00", None, NOON), set()).add(due.weekday())
    assert all(len(weekdays) == 1 for weekdays in moved.values())


@pytest.mark.parametrize("done, steps, minutes, headline", [
    (7, 2, 285, "Last week: 7 tasks done and 4 h 45 min of focus"), (1, 0, 0, "Last week: 1 task done"), (0, 3, 60, "Last week: 3 steps done and 1 h of focus"),
    (0, 0, 25, "Last week: 25 min of focus"), (0, 0, 0, "Last week: a quiet one"),
])
def test_the_headline_names_what_there_was(done, steps, minutes, headline):
    assert weekly_reset._headline({"tasks_done": done, "steps_done": steps, "focus_minutes": minutes}) == headline


def test_no_word_of_it_blames_anybody():
    said = {weekly_reset._word(days, open_tasks) for days in range(8) for open_tasks in ([], [1])}
    assert len(said) == 5
    for text in said:
        assert not any(word in text.lower() for word in ("only", "miss", "fail", "lost", "broke", "late", "behind", "overdue", "should", "!")), text

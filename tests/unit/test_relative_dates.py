"""Deterministic relative-date resolution (backend/relative_dates.py), shared by the syllabus
importer and the quick-add parser: weekdays, "next", tomorrow, semester weeks, month ends,
"in N days/weeks", explicit dates, times, leap days and nonsense."""
from datetime import date, time

import pytest

from relative_dates import resolve_relative_date

ANCHOR = date(2026, 1, 14)            # Wednesday
SEMESTER = date(2026, 1, 12)          # Monday, week 1


@pytest.mark.parametrize("expr, expected", [
    ("due Friday", date(2026, 1, 16)), ("Friday", date(2026, 1, 16)), ("this Friday", date(2026, 1, 16)),
    ("Wednesday", date(2026, 1, 14)), ("next Tuesday", date(2026, 1, 20)), ("next Friday", date(2026, 1, 23)),
    ("tomorrow", date(2026, 1, 15)), ("day after tomorrow", date(2026, 1, 16)), ("Week 3", date(2026, 1, 30)),
    ("Week 3 Monday", date(2026, 1, 26)), ("Monday of week 2", date(2026, 1, 19)), ("end of month", date(2026, 1, 31)),
    ("end of next month", date(2026, 2, 28)), ("end of week", date(2026, 1, 16)), ("in 2 weeks", date(2026, 1, 28)),
    ("in three days", date(2026, 1, 17)), ("Mar 5", date(2026, 3, 5)), ("March 5th, 2026", date(2026, 3, 5)),
    ("5 March", date(2026, 3, 5)), ("2/14", date(2026, 2, 14)), ("Jan 2", date(2027, 1, 2)),
    ("2026-04-01", date(2026, 4, 1)),
])
def test_phrases_resolve_deterministically(expr, expected):
    resolved = resolve_relative_date(expr, ANCHOR, SEMESTER)
    assert resolved is not None and resolved.date == expected


def test_times_are_extracted_alongside_the_date():
    r = resolve_relative_date("due Friday at 11:59pm", ANCHOR, SEMESTER)
    assert r.date == date(2026, 1, 16) and r.time == time(23, 59)
    assert resolve_relative_date("Mar 5 by noon", ANCHOR, SEMESTER).time == time(12, 0)


@pytest.mark.parametrize("expr, day, clock", [
    ("Friday midnight", date(2026, 1, 16), time(23, 59)), ("Friday, 12 a.m.", date(2026, 1, 16), time(0, 0)),
    ("tomorrow 12:30 pm", date(2026, 1, 15), time(12, 30)), ("Jan 30 at 17:05", date(2026, 1, 30), time(17, 5)),
    ("08:00 next Monday", date(2026, 1, 19), time(8, 0)), ("2/14/26", date(2026, 2, 14), None), ("2/14/2027 9pm", date(2027, 2, 14), time(21, 0)),
])
def test_every_way_to_write_a_time_or_a_year(expr, day, clock):
    r = resolve_relative_date(expr, ANCHOR, SEMESTER)
    assert (r.date, r.time) == (day, clock)


@pytest.mark.parametrize("expr", ["Friday 13 pm", "Friday 0am", "Friday at 10:75 pm", "2/30/2026", "30 Feb 2026", "Dec 25 0000"])
def test_a_date_or_time_that_does_not_exist_is_not_guessed(expr):
    assert resolve_relative_date(expr, ANCHOR, SEMESTER) is None


@pytest.mark.parametrize("expr, semester", [("Week 3", None), ("whenever you like", SEMESTER), ("Feb 30", SEMESTER),
                                            ("", SEMESTER), ("   ", SEMESTER), ("13/45", SEMESTER), ("week 0", SEMESTER),
                                            ("in 99999999999 days", SEMESTER), ("in 999999 weeks", SEMESTER)])
def test_unresolvable_phrases_return_none(expr, semester):
    assert resolve_relative_date(expr, ANCHOR, semester) is None


def test_a_semester_that_starts_later_does_not_push_a_date_into_the_year_after():
    christmas = date(2026, 12, 25)
    assert resolve_relative_date("Dec 30", christmas, date(2027, 1, 11)).date == date(2026, 12, 30)
    assert resolve_relative_date("Dec 20", christmas).date == date(2026, 12, 20)                       # written down a few days late
    assert resolve_relative_date("Oct 1", christmas).date == date(2027, 10, 1)
    assert resolve_relative_date("Oct 1", christmas, earliest=date(2026, 8, 24)).date == date(2026, 10, 1)


def test_leap_days_resolve_only_in_leap_years():
    assert resolve_relative_date("Feb 29", date(2028, 1, 10), None).date == date(2028, 2, 29)
    assert resolve_relative_date("2028-02-29", ANCHOR, None).date == date(2028, 2, 29)
    assert resolve_relative_date("2027-02-29", ANCHOR, None) is None


def test_end_of_february_and_year_rollover():
    assert resolve_relative_date("end of month", date(2028, 2, 3), None).date == date(2028, 2, 29)
    assert resolve_relative_date("end of month", date(2027, 2, 3), None).date == date(2027, 2, 28)
    assert resolve_relative_date("tomorrow", date(2026, 12, 31), None).date == date(2027, 1, 1)
    assert resolve_relative_date("next Monday", date(2026, 12, 30), None).date == date(2027, 1, 4)

"""Time zones and dates as they arrive from outside: a browser, a form, an AI reply or an old row."""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo


def zone(name, default=None):
    """The time zone called ``name``, or ``default`` if there is none."""
    try:
        return ZoneInfo(name)
    except (KeyError, ValueError, TypeError, OSError):      # unknown; malformed; not a text; too long for a file name
        return default


def plausible(moment):
    """False for years that can only be a typing mistake. Converting a moment at the edge of the calendar
    (9999-12-31) to another time zone overflows, so one stored date like that would break every page showing it."""
    return 1900 <= moment.year <= 2199


def parse_day(text):
    """``YYYY-MM-DD`` as a date. Raises ValueError for anything else and for implausible years."""
    day = datetime.strptime(str(text), "%Y-%m-%d").date()
    if not plausible(day):
        raise ValueError(f"implausible year: {text}")
    return day

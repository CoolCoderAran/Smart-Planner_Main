"""Time zones, stored times, and dates as they arrive from outside: a browser, a form, an AI reply or an old row."""
from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo


def zone(name, default=None):
    """The time zone called ``name``, or ``default`` if there is none."""
    try:
        return ZoneInfo(name)
    except (KeyError, ValueError, TypeError, OSError):      # unknown; malformed; not a text; too long for a file name
        return default


def user_zone(conn, user_id):
    """The student's time zone."""
    row = conn.execute("SELECT timezone FROM users WHERE id = %s", (user_id,)).fetchone()
    return zone(row["timezone"] if row else None, timezone.utc)


def parse_utc(value):
    """A time from the database or another service (a datetime, or a text in ISO format) with its time zone:
    UTC if it names none. None for nothing and for a text that can't be read."""
    if not isinstance(value, datetime):
        try:
            value = datetime.fromisoformat(str(value).strip())
        except ValueError:
            return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def to_local(value, tz):
    """The same on the clock of ``tz``."""
    moment = parse_utc(value)
    return moment.astimezone(tz) if moment else None


def utc_text(moment):
    """A moment the way the database stores it: UTC, to the second, without naming the time zone."""
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def clock(moment):
    """``5:30 PM``"""
    return moment.strftime("%I:%M %p").lstrip("0")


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


def day_bounds(day, tz):
    """Start and end of a student's day in UTC, written the way the database stores times."""
    start = datetime.combine(day, time.min, tzinfo=tz)
    return utc_text(start), utc_text(start + timedelta(days=1))

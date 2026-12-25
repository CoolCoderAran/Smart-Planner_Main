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


def utc_iso(value):
    """The same for a script: ``2026-03-08T14:00:00Z``. None for nothing and for a text that can't be read."""
    moment = parse_utc(value)
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if moment else None


def clock(moment, use_24h=False):
    """``5:30 PM`` or ``17:30``, for a time or a moment."""
    return moment.strftime("%H:%M") if use_24h else moment.strftime("%I:%M %p").lstrip("0")


def clock_at(minutes, use_24h=False):
    """The same for minutes since midnight."""
    return clock(time(*divmod(int(minutes) % 1440, 60)), use_24h)


def hour_label(hour, use_24h=False):
    """``5 PM`` or ``17:00``"""
    return f"{hour % 24:02d}:00" if use_24h else clock(time(hour % 24)).replace(":00", "")


def duration(minutes):
    """``45 min``, ``3 h``, ``1 h 15 min`` (as SPText.duration in the browser)"""
    hours, rest = divmod(max(0, round(minutes)), 60)
    return " ".join(filter(None, (f"{hours} h" if hours else "", f"{rest} min" if rest or not hours else "")))


def count(number, what):
    """"1 task", "3 tasks"."""
    return f"{number:,} {what}" + ("" if number == 1 else "s")


def day_label(day, today):
    """A day in a few letters that can only mean one: Today, Tomorrow, Fri (of the next six days), Jan 15, or Jan 15, 2028."""
    ahead = (day - today).days
    if 0 <= ahead < 7:
        return ("Today", "Tomorrow")[ahead] if ahead < 2 else day.strftime("%a")
    return f"{day:%b} {day.day}" + (f", {day.year}" if abs(ahead) > 300 else "")


def moment_label(moment, today, use_24h=False):
    """``Today 5:00 PM``, ``Fri 5:00 PM`` or ``Jan 15, 5:00 PM``"""
    day = day_label(moment.date(), today)
    return f"{day}{',' if day[-1].isdigit() else ''} {clock(moment, use_24h)}"


def week_start(day, starts_on="sunday"):
    """The first day of the week that ``day`` is in."""
    return day - timedelta(days=(day.weekday() + (starts_on != "monday")) % 7)


def minutes_of_day(hhmm):
    """``HH:MM`` as minutes since midnight."""
    hours, minutes = str(hhmm).split(":")[:2]
    return int(hours) * 60 + int(minutes)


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

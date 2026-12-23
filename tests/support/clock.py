"""Dates for tests that must hold at whatever moment the suite runs.

The app and PostgreSQL both read the real clock, and so do these helpers: nothing is frozen and
nothing waits. What varies is where the student lives, or how a date is written down.
"""
from datetime import datetime, timedelta, timezone


def noon_zone():
    """A timezone where it is between 12:00 and 13:00 right now (no DST). For a student living there
    "in 10 minutes" is still today and no test run ever crosses midnight."""
    ahead = 12 - datetime.now(timezone.utc).hour
    return f"Etc/GMT{-ahead:+d}" if ahead else "Etc/GMT"         # the Etc names count the other way round


def days_ahead(days, hhmm="10:00"):
    """``YYYY-MM-DD HH:MM:SS`` (UTC), so many days from today: a fixed date would drift out of the
    calendar sync window (30 days back, 180 ahead) as the months go by."""
    return f"{(datetime.now(timezone.utc) + timedelta(days=days)).date().isoformat()} {hhmm}:00"

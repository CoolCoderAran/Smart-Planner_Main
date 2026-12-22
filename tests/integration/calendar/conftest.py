"""Shared setup for the calendar-sync suites: provider credentials configured, inline (synchronous)
sync, and an ``add_event`` row factory that marks the row as locally modified."""
import pytest


@pytest.fixture(scope="module")
def provider_env():
    """Module-wide environment for the OAuth providers (restored afterwards)."""
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("GOOGLE_CLIENT_ID", "gid")
        mp.setenv("GOOGLE_CLIENT_SECRET", "gsecret")
        mp.setenv("APP_BASE_URL", "https://sp.example.com")
        mp.setenv("CALENDAR_SYNC_INLINE", "1")
        yield mp


@pytest.fixture(scope="session")
def add_event(sql):
    def add(uid, title, start, end, *, source="calendar", is_sample=False, all_day=0, desc="", loc=""):
        row = sql.one("""INSERT INTO events (user_id, title, description, location, start_time, end_time, is_all_day,
                                             source, is_sample, local_modified_at)
                         VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s, now() at time zone 'utc') RETURNING id""",
                      uid, title, desc, loc, start, end, all_day, source, is_sample)
        return row["id"]
    return add

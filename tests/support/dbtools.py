"""Helpers that inspect the app's PostgreSQL pool (used by the leak guard)."""
import time


def pool_in_use():
    """Connections currently checked out of the app's pool."""
    import db
    pool = db._pool
    if pool is None:
        return 0
    stats = pool.get_stats()
    return stats.get("pool_size", 0) - stats.get("pool_available", 0)


def wait_for_idle_pool(timeout=2.0):
    """Give background work (e.g. a just-finished request thread) a moment to hand its
    connection back; returns how many are still checked out."""
    deadline = time.monotonic() + timeout
    while pool_in_use() and time.monotonic() < deadline:
        time.sleep(0.02)
    return pool_in_use()


def ended_or_waiting(thread, sql, timeout=10.0):
    """Wait until the thread has ended, or PostgreSQL has it wait for somebody else's lock."""
    deadline = time.monotonic() + timeout
    while thread.is_alive() and time.monotonic() < deadline:
        if sql.scalar("""SELECT COUNT(*) FROM pg_stat_activity
                          WHERE datname = current_database() AND wait_event_type = 'Lock'"""):
            return
        thread.join(0.01)

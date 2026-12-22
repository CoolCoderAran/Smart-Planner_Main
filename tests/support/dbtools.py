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

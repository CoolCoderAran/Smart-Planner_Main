"""Small PostgreSQL-backed rate limiter: the public auth endpoints, and work that keeps a processor busy.

Why not an in-memory counter? Gunicorn runs several workers, so a per-process
counter lets an attacker multiply their allowance by the worker count. A table
shared by every worker avoids that without adding a dependency.

Behaviour
---------
* ``acquire`` counts and records in one step under a lock, before the work it stands for: of requests that
  arrive together, only as many pass as there are slots. ``check`` + ``record`` is for limits on failures.
* Keys (IP addresses, emails) are stored only as salted SHA-256 digests, and
  rows are purged after a day.
* The limiter fails *open*: if the database call fails, the request is allowed
  and the error is logged. A throttle outage must never lock people out of
  logging in.

Client IP
---------
Behind a reverse proxy ``request.remote_addr`` is the proxy, so every visitor
would share one bucket. We read ``X-Forwarded-For`` and take the entry added by
the Nth trusted proxy from the right (``TRUSTED_PROXY_COUNT``, default 1; set
0 to ignore the header). Entries further left are client-supplied and ignored.
"""
from __future__ import annotations

import hashlib
import ipaddress
import logging
import random
from datetime import datetime, timedelta, timezone

from flask import current_app, request

import auth
import config
import db
from api import api_error

logger = logging.getLogger("syllabix.throttle")

_PURGE_AFTER = timedelta(days=1)


def _utc_now() -> datetime:
    # Matches the app's convention: naive UTC in TIMESTAMP WITHOUT TIME ZONE.
    return datetime.now(timezone.utc).replace(tzinfo=None)


def client_ip() -> str:
    trusted = config.trusted_proxies()
    if trusted > 0:
        parts = [p.strip() for p in request.headers.get("X-Forwarded-For", "").split(",") if p.strip()]
        if len(parts) >= trusted:
            return parts[-trusted]
    return request.remote_addr or "unknown"


def visitor() -> str:
    """Where a request comes from, for limits on people nobody knows. An IPv6 connection has 2**64 addresses of its own and
    can take a new one every time, so there it is the network."""
    ip = client_ip()
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    address = getattr(address, "ipv4_mapped", None) or address
    return str(address if address.version == 4 else ipaddress.IPv6Network((int(address), 64), strict=False))


def who(user_id):
    """Whose allowance a request uses up: that of the account. Guests of the demo share one for each place they come from,
    or a new demo would bring a new allowance."""
    return f"guests at {visitor()}" if auth.is_guest() else user_id


def _digest(key) -> str:
    material = f"{current_app.secret_key}|throttle|{str(key).strip().lower()}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _wait(conn, bucket, key, limit, window_seconds) -> int:
    now, window = _utc_now(), timedelta(seconds=window_seconds)
    # The newest hit but limit - 1 has to expire before another one is allowed.
    blocking = conn.execute(
        """SELECT created_at FROM auth_throttle
            WHERE bucket = %s AND key = %s AND created_at > %s
            ORDER BY created_at DESC OFFSET %s LIMIT 1""",
        (bucket, _digest(key), now - window, limit - 1),
    ).fetchone()
    return max(1, int((blocking["created_at"] + window - now).total_seconds()) + 1) if blocking else 0


def _insert(conn, bucket, key) -> None:
    now = _utc_now()
    conn.execute(
        "INSERT INTO auth_throttle (bucket, key, created_at) VALUES (%s, %s, %s)",
        (bucket, _digest(key), now),
    )
    if random.random() < 0.02:  # opportunistic cleanup
        conn.execute("DELETE FROM auth_throttle WHERE created_at < %s", (now - _PURGE_AFTER,))


def _give_up(message: str) -> int:
    logger.warning(message, exc_info=True)
    try:
        db.get_db().rollback()
    except Exception:  # noqa: BLE001
        pass
    return 0


def check(bucket: str, key, limit: int, window_seconds: int) -> int:
    """Return 0 if under the limit, else the seconds until a slot frees up."""
    try:
        return _wait(db.get_db(), bucket, key, limit, window_seconds)
    except Exception:  # noqa: BLE001 - fail open
        return _give_up("Throttle check failed; allowing request.")


def record(bucket: str, key) -> None:
    """Record one hit against ``bucket``/``key``."""
    try:
        conn = db.get_db()
        _insert(conn, bucket, key)
        conn.commit()
    except Exception:  # noqa: BLE001 - fail open
        _give_up("Throttle record failed.")


def acquire(*limits) -> int:
    """Take a slot of every ``(bucket, key, limit, window_seconds)`` and return 0, or take none of them and
    return the seconds until all of them have one."""
    try:
        conn = db.get_db()
        for bucket, key in sorted((bucket, _digest(key)) for bucket, key, _limit, _window in limits):
            db.lock(conn, f"throttle:{bucket}", key)
        wait = max(_wait(conn, *limit) for limit in limits)
        if not wait:
            for bucket, key, _limit, _window in limits:
                _insert(conn, bucket, key)
        conn.commit()
        return wait
    except Exception:  # noqa: BLE001 - fail open
        return _give_up("Throttle acquire failed; allowing request.")


def release(bucket: str, key) -> None:
    """Give the last slot back: it turned out not to count (a login that worked)."""
    try:
        conn = db.get_db()
        conn.execute(
            """DELETE FROM auth_throttle WHERE id =
                   (SELECT id FROM auth_throttle WHERE bucket = %s AND key = %s
                     ORDER BY created_at DESC, id DESC LIMIT 1 FOR UPDATE SKIP LOCKED)""",
            (bucket, _digest(key)),
        )
        conn.commit()
    except Exception:  # noqa: BLE001
        _give_up("Throttle release failed.")


def quota_error(what: str, user_id: int, per_minute: int, per_day: int):
    """For work that keeps a processor busy: None (which takes a slot), or what to tell the student."""
    wait = acquire((f"{what}/minute", who(user_id), per_minute, 60), (f"{what}/day", who(user_id), per_day, 24 * 60 * 60))
    if not wait:
        return None
    if wait < 120:
        return f"Too many {what} in a short period. Please wait a moment and try again."
    return f"You've asked for a lot of {what} today. Try again tomorrow."


def retry_message(seconds: int, why: str = "Too many attempts") -> str:
    if seconds >= 3600:
        wait = f"{(seconds + 3599) // 3600} hour" + ("s" if seconds > 3600 else "")
    elif seconds >= 60:
        minutes = (seconds + 59) // 60
        wait = f"{minutes} minute" + ("s" if minutes != 1 else "")
    else:
        wait = f"{seconds} seconds"
    return f"{why}. Please try again in {wait}."


def refusal(seconds: int):
    """The answer to a script that asked too often."""
    return (*api_error(retry_message(seconds), "RATE_LIMITED", 429, retry_after=seconds), {"Retry-After": str(seconds)})

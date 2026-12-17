"""Small PostgreSQL-backed rate limiter for the public auth endpoints.

Why not an in-memory counter? Gunicorn runs several workers, so a per-process
counter lets an attacker multiply their allowance by the worker count. A table
shared by every worker avoids that without adding a dependency.

Behaviour
---------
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
import logging
import os
import random
from datetime import datetime, timedelta, timezone

from flask import current_app, request

import db

logger = logging.getLogger("smartplanner.throttle")

_PURGE_AFTER = timedelta(days=1)


def _utc_now() -> datetime:
    # Matches the app's convention: naive UTC in TIMESTAMP WITHOUT TIME ZONE.
    return datetime.now(timezone.utc).replace(tzinfo=None)


def client_ip() -> str:
    try:
        trusted = int(os.environ.get("TRUSTED_PROXY_COUNT", "1"))
    except ValueError:
        trusted = 1

    if trusted > 0:
        parts = [p.strip() for p in request.headers.get("X-Forwarded-For", "").split(",") if p.strip()]
        if len(parts) >= trusted:
            return parts[-trusted]
    return request.remote_addr or "unknown"


def _digest(key: str) -> str:
    material = f"{current_app.secret_key}|throttle|{key.strip().lower()}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def check(bucket: str, key: str, limit: int, window_seconds: int) -> int:
    """Return 0 if under the limit, else the seconds until a slot frees up."""
    try:
        now = _utc_now()
        cutoff = now - timedelta(seconds=window_seconds)
        rows = db.get_db().execute(
            """SELECT created_at FROM auth_throttle
                WHERE bucket = %s AND key = %s AND created_at > %s
                ORDER BY created_at ASC""",
            (bucket, _digest(key), cutoff),
        ).fetchall()
        if len(rows) < limit:
            return 0
        # The (len - limit)th oldest hit must expire before another is allowed.
        blocking = rows[len(rows) - limit]["created_at"]
        wait = int((blocking + timedelta(seconds=window_seconds) - now).total_seconds()) + 1
        return max(wait, 1)
    except Exception:  # noqa: BLE001 - fail open
        logger.warning("Throttle check failed; allowing request.", exc_info=True)
        try:
            db.get_db().rollback()
        except Exception:  # noqa: BLE001
            pass
        return 0


def record(bucket: str, key: str) -> None:
    """Record one hit against ``bucket``/``key``."""
    try:
        conn = db.get_db()
        now = _utc_now()
        conn.execute(
            "INSERT INTO auth_throttle (bucket, key, created_at) VALUES (%s, %s, %s)",
            (bucket, _digest(key), now),
        )
        if random.random() < 0.02:  # opportunistic cleanup
            conn.execute("DELETE FROM auth_throttle WHERE created_at < %s", (now - _PURGE_AFTER,))
        conn.commit()
    except Exception:  # noqa: BLE001 - fail open
        logger.warning("Throttle record failed.", exc_info=True)
        try:
            db.get_db().rollback()
        except Exception:  # noqa: BLE001
            pass


def retry_message(seconds: int) -> str:
    if seconds >= 3600:
        wait = f"{(seconds + 3599) // 3600} hour" + ("s" if seconds > 3600 else "")
    elif seconds >= 60:
        minutes = (seconds + 59) // 60
        wait = f"{minutes} minute" + ("s" if minutes != 1 else "")
    else:
        wait = f"{seconds} seconds"
    return f"Too many attempts. Please try again in {wait}."



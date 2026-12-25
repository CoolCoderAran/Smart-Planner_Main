"""Password-reset tokens (table password_reset_tokens).

A token leaves the server in one mail and nowhere else; the table has its SHA-256, so reading the database is not enough
to use one. It works once, for half an hour, and only while the password and the address of its account stay the same:
following the link proves control of exactly that address.

Everything here locks the account first and its tokens second. So a reset, another reset, a new request and a change in
the settings take turns, and none of them can act on what another one is just changing. The caller commits.
"""
from __future__ import annotations

import hashlib
import re
import secrets
from datetime import timedelta

LIFETIME = timedelta(minutes=30)
MINUTES = int(LIFETIME.total_seconds() // 60)       # for the texts
KEPT = timedelta(days=1)


def hide_links(record) -> bool:
    """A logging filter that takes the tokens out of requested addresses."""
    record.msg, record.args = re.sub(r"(/(?:reset-password|restore-address)/)[^\s/?]+", r"\1...", record.getMessage()), ()
    return True


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def issue(conn, email: str) -> str | None:
    """A new token for the account with this address (in lower case), or None if there is no such account. A guest of the
    demo has none that could be reset."""
    token = secrets.token_urlsafe(32)
    user = conn.execute(
        "SELECT id FROM users WHERE lower(email) = %s AND NOT is_demo ORDER BY id LIMIT 1 FOR UPDATE", (email,)).fetchone()
    if user is None:
        return None
    conn.execute("DELETE FROM password_reset_tokens WHERE user_id = %s AND created_at < now() - %s", (user["id"], KEPT))
    conn.execute("INSERT INTO password_reset_tokens (user_id, token_hash, expires_at) VALUES (%s, %s, now() + %s)",
                 (user["id"], _digest(token), LIFETIME))
    return token


def find(conn, token: str):
    """``("ok", {id, email} of its account)``, or ``("expired", None)`` or ``("invalid", None)``. Changes nothing."""
    row = conn.execute(
        """SELECT u.id, u.email, t.used_at IS NOT NULL AS used, t.expires_at <= now() AS expired
             FROM password_reset_tokens t JOIN users u ON u.id = t.user_id WHERE t.token_hash = %s""",
        (_digest(token),)).fetchone()
    if row is None or row["used"]:
        return "invalid", None
    return ("expired", None) if row["expired"] else ("ok", row)


def redeem(conn, user_id: int, token: str, password_hash: str) -> bool:
    """Use the token up and set the password, or do neither (False) if it was used or withdrawn in the meantime."""
    conn.execute("SELECT 1 FROM users WHERE id = %s FOR UPDATE", (user_id,))
    used = conn.execute(
        """UPDATE password_reset_tokens SET used_at = now()
            WHERE token_hash = %s AND used_at IS NULL AND expires_at > now() RETURNING user_id""",
        (_digest(token),)).fetchone()
    if used is None:
        return False
    # The link proves control of the address, so it counts as verified. The new session_version signs the account out
    # everywhere.
    conn.execute(
        """UPDATE users SET password_hash = %s, email_verified = TRUE, password_set = TRUE,
                            session_version = COALESCE(session_version, 0) + 1
            WHERE id = %s""",
        (password_hash, used["user_id"]))
    withdraw(conn, used["user_id"])
    return True


def withdraw(conn, user_id: int) -> None:
    """Every link that is still out there stops working. For whoever has just changed the password or the address."""
    conn.execute("UPDATE password_reset_tokens SET used_at = now() WHERE user_id = %s AND used_at IS NULL", (user_id,))

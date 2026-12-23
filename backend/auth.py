import base64
import hashlib
import secrets
from functools import wraps

from flask import g, redirect, request, session, url_for

import db
from api import api_error, wants_json

_UNSET = object()


def same_secret(a, b):
    """Compare two texts without telling, by the time it takes, how much of them is right."""
    return secrets.compare_digest(str(a or "").encode(), str(b or "").encode())


def pkce_pair():
    """A secret for one OAuth sign-in, and what of it goes into the address (RFC 7636)."""
    verifier = secrets.token_urlsafe(64)
    return verifier, base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


def get_authenticated_user_id():
    """Return the signed-in user's id, or None.

    The session cookie is only trusted while the account still exists and its
    ``session_version`` matches; bumping the version (password change, "sign out
    other devices") invalidates every other browser at once.
    """
    cached = g.get("_auth_user_id", _UNSET)
    if cached is not _UNSET:
        return cached

    user_id = session.get("user_id")
    if user_id is not None:
        row = db.get_db().execute(
            "SELECT session_version FROM users WHERE id = %s", (user_id,)
        ).fetchone()
        if row is None or (row["session_version"] or 0) != session.get("sv", 0):
            session.clear()
            user_id = None

    g._auth_user_id = user_id
    return user_id


def _signed_in(refuse):
    """A decorator that gives the view the student's id; without a valid session ``refuse()`` answers."""
    def decorator(view):
        @wraps(view)
        def decorated(*args, **kwargs):
            user_id = get_authenticated_user_id()
            return refuse() if user_id is None else view(user_id, *args, **kwargs)
        return decorated
    return decorator


def _refuse():
    return api_error("Unauthorized access.", "AUTH_REQUIRED", 401)


def _login_page():
    return redirect(url_for("login"))


def _refuse_or_login_page():
    changes_something = request.method in {"POST", "PUT", "PATCH", "DELETE"}
    return _refuse() if changes_something or wants_json() else _login_page()


require_auth = _signed_in(_refuse_or_login_page)
require_auth_json = _signed_in(_refuse)             # data that a page gets with a plain fetch()
require_auth_page = _signed_in(_login_page)         # a page, also when a script refreshes it

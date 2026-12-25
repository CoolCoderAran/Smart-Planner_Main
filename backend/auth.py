import base64
import hashlib
import secrets
from functools import wraps

from flask import flash, g, make_response, redirect, request, session, url_for

import db
from api import api_error, wants_json

_UNSET = object()
DEMO_HOURS = 24                 # after that a guest of the demo (demo.py) is signed out, and the account may be deleted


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
    other devices") invalidates every other browser at once. A guest's ends with the demo.
    """
    cached = g.get("_auth_user_id", _UNSET)
    if cached is not _UNSET:
        return cached

    user_id = session.get("user_id")
    if user_id is not None:
        row = db.get_db().execute(
            """SELECT session_version, is_demo,
                      is_demo AND created_at < (now() AT TIME ZONE 'UTC') - %s * interval '1 hour' AS over
                 FROM users WHERE id = %s""", (DEMO_HOURS, user_id)
        ).fetchone()
        # A cookie of the demo never opens a student's account, not even if a restored backup gives out its number once more.
        was_demo = session.get("demo", False)
        if row is None or row["over"] or row["is_demo"] != was_demo or (row["session_version"] or 0) != session.get("sv", 0):
            session.clear()
            if was_demo:
                flash("The demo has ended. Start it again, or create a free account.", "demo")
            user_id = None
        else:
            g._auth_is_guest = row["is_demo"]

    g._auth_user_id = user_id
    return user_id


def is_guest():
    """Is this a guest of the demo (demo.py)? They have an account like every student, but a borrowed one."""
    return get_authenticated_user_id() is not None and g.get("_auth_is_guest", False)


def has_account():
    """Is somebody signed in to an account of their own? A guest isn't, and may still log in or sign up."""
    return get_authenticated_user_id() is not None and not is_guest()


def sign_out():
    """Nobody is signed in in this browser any more, and in this request neither."""
    session.clear()
    g.pop("_auth_user_id", None)


def _signed_in(refuse):
    """A decorator that gives the view the student's id; without a valid session ``refuse()`` answers."""
    def decorator(view):
        @wraps(view)
        def decorated(*args, **kwargs):
            user_id = get_authenticated_user_id()
            return refuse() if user_id is None else view(user_id, *args, **kwargs)
        return decorated
    return decorator


def outdated(message, code, status):
    """The answer to a page that is older than the session: signed out, or out and in again, in another tab or on purpose on another
    device. By the header static/toast.js knows on any page that nothing will work there before it is reloaded, and says so."""
    response = make_response(api_error(message, code, status))
    response.headers["X-Page-Outdated"] = "1"
    return response


def _refuse():
    return outdated("You’re logged out. Log in, then try again.", "AUTH_REQUIRED", 401)


def _login_page():
    return redirect(url_for("login"))


def _refuse_or_login_page():
    changes_something = request.method in {"POST", "PUT", "PATCH", "DELETE"}
    return _refuse() if changes_something or wants_json() else _login_page()


require_auth = _signed_in(_refuse_or_login_page)
require_auth_json = _signed_in(_refuse)             # data that a page gets with a plain fetch()
require_auth_page = _signed_in(_login_page)         # a page, also when a script refreshes it

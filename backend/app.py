import base64
import hashlib
import json
from datetime import datetime, timedelta, timezone
import re
import os
import secrets
import time
from pathlib import Path
import sys
from urllib.parse import urlencode
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import requests
from dotenv import load_dotenv
from flask import (
    Flask,
    flash,
    g,
    jsonify,
    make_response,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from psycopg import errors as pg_errors
from werkzeug.exceptions import HTTPException
from werkzeug.security import check_password_hash, generate_password_hash

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# Load environment variables before application configuration.
load_dotenv()

# These modules define Blueprints and do not import app.py.
import achievements
import ai
import ai_metrics
import calendar_hub
import calendar_sync
import dashboard_data
import db
import email_service
import focus
import focus_cockpit
import analytics_api
import intelligence
import rules_api
import onboarding
import planner
import planner_view
import cognitive_api
import sample_seeder
import terra_context
import settings_store
import streaks
import throttle

from auth import get_authenticated_user_id, require_auth


BASE_DIR = Path(__file__).resolve().parent.parent

app = Flask(
    __name__,
    template_folder=BASE_DIR / "templates",
    static_folder=BASE_DIR / "static",
)

SECRET_KEY = os.environ.get("SECRET_KEY")
if not SECRET_KEY:
    raise RuntimeError(
        "SECRET_KEY must be configured before starting Syllabix."
    )

app.secret_key = SECRET_KEY
app.permanent_session_lifetime = timedelta(days=30)

app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("FLASK_ENV") == "production",
)

# Register request cleanup. Database schema setup is an explicit deployment
# step (`flask --app app init-db`), not an import-time side effect.
db.init_app(app)
ai_metrics.init_app(app)


@app.cli.command("init-db")
def init_db_command():
    """Create the PostgreSQL schema and seed canonical achievements."""
    db.init_db()
    print("Syllabix PostgreSQL schema initialized.")


app.register_blueprint(planner.planner_bp)
app.register_blueprint(calendar_sync.calendar_bp)
app.register_blueprint(calendar_hub.calendar_hub_bp)
app.register_blueprint(calendar_hub.calendar_feed_bp)
app.register_blueprint(ai.ai_bp)
app.register_blueprint(focus.focus_bp)
app.register_blueprint(focus_cockpit.focus_cockpit_bp)
app.register_blueprint(analytics_api.analytics_bp)
app.register_blueprint(settings_store.settings_bp)
app.register_blueprint(onboarding.onboarding_bp)
app.register_blueprint(intelligence.intelligence_bp)
app.register_blueprint(rules_api.rules_bp)
app.register_blueprint(planner_view.planner_view_bp)
app.register_blueprint(cognitive_api.cognitive_bp)

# 25 MB cap for syllabus PDF uploads (the ingest service enforces 10 MB per PDF).
app.config.setdefault("MAX_CONTENT_LENGTH", 25 * 1024 * 1024)


@app.context_processor
def inject_csrf_token():
    return {"csrf_token": csrf_token}


_NAV_SECTIONS = (
    ("/dashboard", "dashboard"),
    ("/settings", "settings"),
    ("/planner", "planner"),
    ("/calendar", "calendar"),
    ("/ai", "ai"),
    ("/study", "focus"),
    ("/focus", "focus"),
    ("/analytics", "analytics"),
)


@app.context_processor
def inject_user_prefs():
    """Expose the signed-in user's display preferences to every template."""
    return {"user_prefs": settings_store.request_prefs()}


@app.template_filter("clock")
def clock_filter(value):
    """Format 'HH:MM' strings or datetimes using the user's 12h/24h preference."""
    if value in (None, ""):
        return ""
    use_24h = settings_store.request_prefs().get("time_format") == "24h"
    if isinstance(value, str):
        try:
            value = datetime.strptime(value[:5], "%H:%M")
        except ValueError:
            return value
    if use_24h:
        return value.strftime("%H:%M")
    text = value.strftime("%I:%M %p")
    return text[1:] if text.startswith("0") else text


@app.context_processor
def inject_active_page():
    """Tell the workspace sidebar which link to highlight."""
    path = request.path
    for prefix, name in _NAV_SECTIONS:
        if path == prefix or path.startswith(prefix + "/"):
            return {"active_page": name}
    return {"active_page": None}


def csrf_token():
    token = session.get("csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        session["csrf_token"] = token
    return token


@app.before_request
def apply_onboarding_schema_once():
    """Lazy Cycle 4 migration, once per process, BEFORE this request opens its own DB
    connection (see db.ensure_onboarding_schema for why the order matters). After the
    first success this is a single boolean check."""
    if request.endpoint == "static":
        return
    if not db._auth_schema_ready:
        db.ensure_auth_schema()          # Cycle 3 migration: same deadlock class, same fix
    if not db._onboarding_schema_ready:
        db.ensure_onboarding_schema()
    if not db._calendar_schema_ready:
        db.ensure_calendar_schema()      # MegaCycle 1: needs is_sample from the line above
    if not db._intelligence_schema_ready:
        db.ensure_intelligence_schema()  # Syllabix Intelligence v2
    if not db._sql_migrations_ready:
        db.ensure_sql_migrations()       # versioned backend/migrations/*.sql (symbolic rules)


@app.before_request
def protect_state_changes():
    if request.method not in {"POST", "PUT", "PATCH", "DELETE"}:
        return None

    # One-click unsubscribe (RFC 8058) is a bare POST from a mail client with no
    # session or form token. The signed, unguessable token in the URL is its credential.
    if request.endpoint == "unsubscribe":
        return None

    expected = session.get("csrf_token") or csrf_token()
    
    # Extract supplied CSRF token from header, form, or JSON body
    supplied = request.headers.get("X-CSRF-Token") or request.form.get("csrf_token")
    if not supplied and request.is_json:
        json_data = request.get_json(silent=True) or {}
        supplied = json_data.get("csrf_token")

    if not secrets.compare_digest(str(supplied or ""), str(expected or "")):
        if request.path.startswith("/api/") or request.is_json or request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return jsonify({"error": "CSRF validation failed.", "code": "CSRF_FAILED"}), 403
        flash("Your form expired. Please try again.")
        fallback = "dashboard" if get_authenticated_user_id() is not None else "login"
        return redirect(request.referrer or url_for(fallback))
    return None


@app.after_request
def add_security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault(
        "Content-Security-Policy",
        "frame-ancestors 'none'; object-src 'none'; base-uri 'self'",
    )
    return response


# ---------------------------------------------------------------------------
# Error handlers
# ---------------------------------------------------------------------------

_ERROR_COPY = {
    404: ("Page not found", "That page doesn't exist or has moved. Check the address, or head back and pick up where you left off."),
    403: ("Access denied", "You don't have permission to open this page."),
    405: ("That didn't work", "This page can't be used that way. Head back and try again."),
    429: ("Slow down a little", "You're making requests faster than we can keep up with. Wait a moment and try again."),
    500: ("Something went wrong", "That one's on us. Your work is safe. Try again in a moment, and tell us if it keeps happening."),
}


def _error_page(code, name=None):
    title, message = _ERROR_COPY.get(code) or _ERROR_COPY[500 if code >= 500 else 404]
    if code not in _ERROR_COPY and name:
        title = name
    return render_template("error.html", code=code, title=title, message=message)


def _wants_json():
    return (
        request.path.startswith("/api/")
        or request.is_json
        or request.headers.get("X-Requested-With") == "XMLHttpRequest"
    )


@app.errorhandler(404)
def not_found(e):
    if _wants_json():
        return jsonify({"error": "Not found.", "code": "NOT_FOUND"}), 404
    return _error_page(404), 404


@app.errorhandler(500)
def internal_error(e):
    app.logger.exception("Unhandled server error")
    if _wants_json():
        return jsonify({"error": "An internal server error occurred.", "code": "INTERNAL_ERROR"}), 500
    return _error_page(500), 500


@app.errorhandler(Exception)
def handle_unexpected_error(e):
    # Let Flask answer normal HTTP errors (405, 413, ...) with the right status
    # instead of turning them into a generic 500.
    if isinstance(e, HTTPException):
        if _wants_json():
            return jsonify({
                "error": e.description,
                "code": e.name.upper().replace(" ", "_"),
            }), e.code
        return _error_page(e.code or 500, e.name), (e.code or 500)

    app.logger.exception("Unexpected error")
    if _wants_json():
        return jsonify({"error": "An unexpected error occurred.", "code": "UNEXPECTED_ERROR"}), 500
    return _error_page(500), 500


def _json_error(message, code, status):
    return jsonify({"error": message, "code": code}), status

def _auth_redirect():
    # Only return JSON errors for data-modifying API/AJAX calls.
    # Standard page navigations (GET) must always redirect to the login page.
    if request.method in {"POST", "PUT", "PATCH", "DELETE"} and (
        request.path.startswith("/api/")
        or request.is_json
        or request.headers.get("X-Requested-With") == "XMLHttpRequest"
    ):
        return _json_error("Unauthorized access.", "AUTH_REQUIRED", 401)
    return redirect(url_for("login"))


def _parse_positive_minutes(value, maximum=1440):
    try:
        minutes = int(value)
    except (TypeError, ValueError):
        return None
    return minutes if 1 <= minutes <= maximum else None


def _utc_now():
    return datetime.now(timezone.utc)


def _utc_today():
    return _utc_now().date().isoformat()


def _parse_utc_timestamp(value):
    if not value:
        return None
    try:
        clean_str = str(value).replace(" ", "T").replace("Z", "+00:00")
        parsed = datetime.fromisoformat(clean_str)
    except (ValueError, TypeError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


# ---------------------------------------------------------------------------
# Timezone Utilities
# ---------------------------------------------------------------------------

def _get_user_timezone(user_id=None):
    """Resolve user timezone from explicit ID, request header, or fallback to UTC."""
    if user_id:
        user = _user_row(user_id)
        if user and user["timezone"]:
            try:
                return ZoneInfo(user["timezone"])
            except ZoneInfoNotFoundError:
                pass

    # Client-supplied timezone header support (e.g. 'America/New_York')
    header_tz = request.headers.get("X-Timezone")
    if header_tz:
        try:
            return ZoneInfo(header_tz)
        except ZoneInfoNotFoundError:
            pass

    return timezone.utc


def _user_now(user_id=None):
    """Return the current localized datetime for the specified user."""
    return datetime.now(_get_user_timezone(user_id))


def _user_today(user_id=None):
    """Return the current local date (YYYY-MM-DD) for the specified user."""
    return _user_now(user_id).date().isoformat()


def _user_day_utc_bounds(user_id=None, target_date=None):
    """Return UTC start and end ISO strings representing a user's local day."""
    tz = _get_user_timezone(user_id)
    if target_date is None:
        local_date = datetime.now(tz).date()
    elif isinstance(target_date, str):
        local_date = datetime.strptime(target_date, "%Y-%m-%d").date()
    else:
        local_date = target_date

    start_local = datetime.combine(local_date, datetime.min.time(), tzinfo=tz)
    end_local = start_local + timedelta(days=1)

    start_utc = start_local.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    end_utc = end_local.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    return start_utc, end_utc


def _user_row(user_id):
    return db.get_db().execute(
        """SELECT id, username, password_hash, display_name,
                  default_focus_mins, break_mins, ai_tone, timezone
           FROM users WHERE id = %s""",
        (user_id,),
    ).fetchone()


def _dashboard_suggestion(active_tasks, today_events, focus_today):
    if not active_tasks and not today_events:
        return "Your plan is clear right now. Add a task or schedule a focus block when you are ready."
    if active_tasks:
        next_task = sorted(
            active_tasks,
            key=lambda task: (task.get("priority", 2), task.get("due_date") or "9999-12-31", task["id"]),
        )[0]
        if focus_today == 0:
            return f"Start with {next_task['title']} and log one focused session before switching tasks."
        return f"Keep momentum by moving next to {next_task['title']} while your focus streak is warm."
    return "Your task list is light today. Protect your calendar commitments and use open time for review."


# ---------------------------------------------------------------------------
# Public / auth routes
# ---------------------------------------------------------------------------

@app.route("/")
def home():
    if get_authenticated_user_id() is not None:
        return redirect(url_for("dashboard"))
    return render_template("home.html")


@app.route("/about")
def about():
    return render_template("about.html")


def _email_is_plausible(email):
    """Return whether email has a plausible basic address syntax.

    This checks syntax only; it does not verify that the mailbox exists.
    """
    if not isinstance(email, str) or len(email) > 254:
        return False

    return bool(
        re.fullmatch(
            r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+"
            r"@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
            r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+",
            email,
        )
    )


def _password_is_secure(password):
    return settings_store.password_is_secure(password)


# ---------------------------------------------------------------------------
# Auth helpers (rate limits, error responses, generated usernames)
# ---------------------------------------------------------------------------

# (max attempts, window in seconds)
LOGIN_ID_FAILURES = (8, 15 * 60)       # failed logins per email/username
LOGIN_IP_FAILURES = (25, 15 * 60)      # failed logins per client IP
SIGNUP_ATTEMPTS = (15, 60 * 60)        # sign-up attempts per client IP
NEWSLETTER_ATTEMPTS = (10, 60 * 60)    # newsletter sign-ups per client IP
VERIFY_RESEND_MINUTE = (1, 60)         # verification emails per user: 1 per 60 s
VERIFY_RESEND_HOURLY = (5, 60 * 60)      # ...and 5 per hour

# Burned on unknown accounts so response time doesn't reveal which emails exist.
_DUMMY_PASSWORD_HASH = generate_password_hash("syllabix-dummy-password")


def _is_ajax():
    return request.is_json or request.headers.get("X-Requested-With") == "XMLHttpRequest"


def _truthy(value):
    return str(value).strip().lower() in ("true", "1", "on", "yes")


def _auth_failure(template, message, code, status, *, retry_after=None, **context):
    """Answer a failed auth attempt.

    XHR/JSON clients get JSON. Plain form posts re-render the page with an
    inline error and the user's input preserved (no flash + redirect).
    """
    if _is_ajax():
        body = {"error": message, "code": code}
        if retry_after:
            body["retry_after"] = retry_after
        response = jsonify(body)
        response.status_code = status
    else:
        response = make_response(render_template(template, error=message, **context), status)
    if retry_after:
        response.headers["Retry-After"] = str(retry_after)
    return response


def _start_session(user_id, username, session_version=0):
    """Sign a browser in. Rotating the CSRF token on login prevents fixation."""
    session.clear()
    session.permanent = True
    session["user_id"] = user_id
    session["username"] = username
    session["sv"] = session_version or 0
    g.pop("_auth_user_id", None)
    session["csrf_token"] = secrets.token_urlsafe(32)


def _username_candidate(email, suffix=""):
    local = email.split("@", 1)[0].lower()
    base = re.sub(r"[^a-z0-9._-]", "", local).strip("._-")[:30] or "user"
    return base + suffix


def _display_name_from_email(email):
    local = re.sub(r"\+.*$", "", email.split("@", 1)[0])
    words = [w for w in re.split(r"[._\-\s]+", local) if w]
    return (" ".join(w.capitalize() for w in words[:3]) or "Student")[:50]


def _subscribe_email(email, *, welcome=True):
    """Record a newsletter opt-in, sync it to Resend, and (for a new opt-in)
    queue the confirmation email. Never raises; all email work is backgrounded."""
    conn = None
    try:
        db.ensure_auth_schema()
        conn = db.get_db()
        inserted = conn.execute(
            """INSERT INTO newsletter_subscribers (email)
               VALUES (%s) ON CONFLICT (email) DO NOTHING RETURNING email""",
            (email,),
        ).fetchone()
        conn.execute(
            "UPDATE users SET newsletter_subscribed = TRUE WHERE lower(email) = %s",
            (email,),
        )
        conn.commit()
    except Exception:
        if conn is not None:
            conn.rollback()
        app.logger.warning("Could not store newsletter subscription.", exc_info=True)
        return False
    email_service.sync_newsletter_contact(email, subscribed=True)
    if welcome and inserted is not None:
        email_service.send_newsletter_welcome_email(email)
    return True


def _unsubscribe_email(email):
    """Opt an address out everywhere we keep it. Never raises."""
    conn = None
    try:
        db.ensure_auth_schema()
        conn = db.get_db()
        conn.execute(
            "UPDATE users SET newsletter_subscribed = FALSE WHERE lower(email) = %s",
            (email,),
        )
        conn.execute("DELETE FROM newsletter_subscribers WHERE lower(email) = %s", (email,))
        conn.commit()
    except Exception:
        if conn is not None:
            conn.rollback()
        app.logger.warning("Could not process unsubscribe.", exc_info=True)
        return False
    email_service.sync_newsletter_contact(email, subscribed=False)
    return True


@app.route("/signup", methods=["GET", "POST"])
def signup():
    if get_authenticated_user_id() is not None:
        return redirect(url_for("dashboard"))

    if request.method == "GET":
        return render_template("signup.html", google_signin_url=_google_signin_url())

    db.ensure_auth_schema()
    data = (request.get_json(silent=True) if request.is_json else request.form) or {}
    email = str(data.get("email", "")).strip().lower()
    password = str(data.get("password", ""))
    newsletter = _truthy(data.get("newsletter"))
    tz_name = str(data.get("timezone", "UTC")).strip()
    # Legacy API clients may still send a username; the web form does not.
    legacy_username = str(data.get("username", "")).strip()
    ctx = {"email": email, "newsletter": newsletter,
           "google_signin_url": _google_signin_url()}

    try:
        ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        tz_name = "UTC"

    ip = throttle.client_ip()
    wait = throttle.check("signup_ip", ip, *SIGNUP_ATTEMPTS)
    if wait:
        return _auth_failure("signup.html", throttle.retry_message(wait),
                             "RATE_LIMITED", 429, retry_after=wait, **ctx)
    throttle.record("signup_ip", ip)

    if not email or not password:
        error = ("Please fill in all fields.", "VALIDATION_FAILED")
    elif not _email_is_plausible(email):
        error = ("Please enter a valid email address.", "VALIDATION_FAILED")
    elif len(legacy_username) > 50:
        error = ("Username must be 50 characters or fewer.", "VALIDATION_FAILED")
    elif "confirm_password" in data and str(data.get("confirm_password")) != password:
        error = ("Passwords do not match.", "VALIDATION_FAILED")
    elif not _password_is_secure(password):
        error = ("Password must contain 12+ characters, uppercase, lowercase, number, and symbol.",
                 "VALIDATION_FAILED")
    else:
        error = None
    if error:
        return _auth_failure("signup.html", error[0], error[1], 400, **ctx)

    conn = db.get_db()
    exists_message = "An account with this email already exists. Try logging in instead."
    if conn.execute("SELECT 1 FROM users WHERE lower(email) = %s", (email,)).fetchone():
        return _auth_failure("signup.html", exists_message, "USER_EXISTS", 409, **ctx)

    password_hash = generate_password_hash(password)
    display_name = _display_name_from_email(email)
    user_id = None
    username = None
    for attempt in range(6):
        if attempt == 0 and legacy_username:
            username = legacy_username
        else:
            suffix = "" if attempt == 0 else str(secrets.randbelow(9000) + 1000)
            username = _username_candidate(email, suffix)
        try:
            cursor = conn.execute(
                """INSERT INTO users
                       (username, email, password_hash, display_name, timezone,
                        email_verified, newsletter_subscribed)
                   VALUES (%s, %s, %s, %s, %s, FALSE, %s)
                   RETURNING id""",
                (username, email, password_hash, display_name, tz_name, newsletter),
            )
            user_id = cursor.fetchone()["id"]
            conn.commit()
            break
        except pg_errors.UniqueViolation as exc:
            conn.rollback()
            if "email" in (exc.diag.constraint_name or ""):
                return _auth_failure("signup.html", exists_message, "USER_EXISTS", 409, **ctx)
            if attempt == 0 and legacy_username:
                return _auth_failure("signup.html", "That username is already taken.",
                                     "USER_EXISTS", 409, **ctx)
            # Generated username collided: retry with a numeric suffix.
        except Exception:
            conn.rollback()
            app.logger.exception("Sign-up insert failed")
            break

    if user_id is None:
        return _auth_failure("signup.html",
                             "We couldn't create your account. Please try again.",
                             "SIGNUP_FAILED", 500, **ctx)

    _start_session(user_id, username, 0)

    # Deferred, non-blocking side effects: neither can fail the sign-up.
    if newsletter:
        _subscribe_email(email, welcome=False)  # the welcome email below carries the opt-in
    email_service.send_welcome_and_verification_email(email, newsletter=newsletter)

    if _is_ajax():
        return jsonify({"success": True, "redirect": url_for("dashboard")})
    return redirect(url_for("dashboard"))


@app.route("/login", methods=["GET", "POST"])
def login():
    if get_authenticated_user_id() is not None:
        return redirect(url_for("dashboard"))

    if request.method == "GET":
        return render_template("login.html", google_signin_url=_google_signin_url())

    db.ensure_auth_schema()
    data = (request.get_json(silent=True) if request.is_json else request.form) or {}
    # The form sends "email". Legacy clients send "username"; both still work.
    identifier = str(data.get("email") or data.get("username") or "").strip()
    password = str(data.get("password", ""))
    ctx = {"email": identifier, "google_signin_url": _google_signin_url()}

    ip = throttle.client_ip()
    wait = max(
        throttle.check("login_id", identifier, *LOGIN_ID_FAILURES) if identifier else 0,
        throttle.check("login_ip", ip, *LOGIN_IP_FAILURES),
    )
    if wait:
        return _auth_failure("login.html", throttle.retry_message(wait),
                             "RATE_LIMITED", 429, retry_after=wait, **ctx)

    conn = db.get_db()
    row = None
    if identifier:
        if "@" in identifier:
            row = conn.execute(
                """SELECT id, username, password_hash, session_version FROM users
                    WHERE lower(email) = %s ORDER BY id LIMIT 1""",
                (identifier.lower(),),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT id, username, password_hash, session_version FROM users WHERE username = %s",
                (identifier,),
            ).fetchone()

    password_ok = check_password_hash(row["password_hash"] if row else _DUMMY_PASSWORD_HASH, password)
    if not identifier or not password or not row or not password_ok:
        if identifier:
            throttle.record("login_id", identifier)
        throttle.record("login_ip", ip)
        return _auth_failure("login.html", "Invalid email or password.",
                             "INVALID_CREDENTIALS", 401, **ctx)

    _start_session(row["id"], row["username"], row["session_version"])

    if _is_ajax():
        return jsonify({"success": True, "redirect": url_for("dashboard")})
    return redirect(url_for("dashboard"))


# ---------------------------------------------------------------------------
# Google Sign-In (OpenID Connect, authorization-code flow + PKCE)
#
# Deliberately separate from the post-login Google *Calendar* connect in
# calendar_sync.py: different redirect URI, minimal scopes (identity only), and it
# creates/finds an account instead of attaching tokens to one.
#
# Env:  GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET      (shared with Calendar)
#       GOOGLE_SIGNIN_REDIRECT_URI                    (optional; default
#           APP_BASE_URL + /auth/google/callback; register it in Google Cloud)
# ---------------------------------------------------------------------------

GOOGLE_AUTH_ENDPOINT = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"
GOOGLE_ISSUERS = ("https://accounts.google.com", "accounts.google.com")
GOOGLE_SIGNIN_ATTEMPTS = (20, 15 * 60)       # callbacks per client IP
GOOGLE_FLOW_MAX_AGE = 10 * 60                # seconds a started sign-in stays valid


def _google_signin_configured():
    return bool(os.environ.get("GOOGLE_CLIENT_ID") and os.environ.get("GOOGLE_CLIENT_SECRET"))


def _google_signin_url():
    """URL for the "Continue with Google" button, or None when not configured."""
    return url_for("google_signin") if _google_signin_configured() else None


def _google_redirect_uri():
    explicit = os.environ.get("GOOGLE_SIGNIN_REDIRECT_URI", "").strip()
    if explicit:
        return explicit
    base = os.environ.get("APP_BASE_URL", "").strip().rstrip("/") or request.url_root.rstrip("/")
    return base + "/auth/google/callback"


def _b64url(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _google_fail(message):
    """Back to /login with the reason shown inline (login.html renders flashes)."""
    flash(message)
    return redirect(url_for("login"))


@app.route("/auth/google")
def google_signin():
    if get_authenticated_user_id() is not None:
        return redirect(url_for("dashboard"))
    if not _google_signin_configured():
        return _google_fail("Google sign-in isn't available right now. Please use your email and password.")

    tz_name = str(request.args.get("tz", "UTC")).strip()
    try:
        ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        tz_name = "UTC"

    state = secrets.token_urlsafe(24)
    nonce = secrets.token_urlsafe(24)
    verifier = secrets.token_urlsafe(64)
    session["google_signin"] = {
        "state": state, "nonce": nonce, "verifier": verifier,
        "tz": tz_name, "ts": int(time.time()),
    }

    params = {
        "client_id": os.environ["GOOGLE_CLIENT_ID"],
        "redirect_uri": _google_redirect_uri(),
        "response_type": "code",
        "scope": "openid email profile",     # identity only; Calendar has its own consent
        "state": state,
        "nonce": nonce,
        "code_challenge": _b64url(hashlib.sha256(verifier.encode("ascii")).digest()),
        "code_challenge_method": "S256",
        "prompt": "select_account",
    }
    return redirect(f"{GOOGLE_AUTH_ENDPOINT}?{urlencode(params)}")


def _google_claims(code, pending):
    """Exchange the code and return validated ID-token claims, or None.

    The ID token comes straight from Google's token endpoint over TLS, so per
    OpenID Connect Core 3.1.3.7 its signature need not be re-verified; we still
    check issuer, audience, expiry and the nonce bound to this browser.
    """
    try:
        response = requests.post(
            GOOGLE_TOKEN_ENDPOINT,
            data={
                "client_id": os.environ["GOOGLE_CLIENT_ID"],
                "client_secret": os.environ["GOOGLE_CLIENT_SECRET"],
                "code": code,
                "code_verifier": pending["verifier"],
                "grant_type": "authorization_code",
                "redirect_uri": _google_redirect_uri(),
            },
            timeout=10,
        )
        if response.status_code != 200:
            app.logger.warning("Google sign-in token exchange failed: HTTP %s", response.status_code)
            return None
        id_token = response.json().get("id_token", "")
        payload = id_token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (requests.RequestException, ValueError, IndexError, KeyError, TypeError):
        app.logger.warning("Google sign-in token exchange failed.", exc_info=True)
        return None

    client_id = os.environ["GOOGLE_CLIENT_ID"]
    aud = claims.get("aud")
    audience_ok = aud == client_id or (isinstance(aud, list) and client_id in aud)
    if (claims.get("iss") not in GOOGLE_ISSUERS or not audience_ok
            or int(claims.get("exp", 0)) < time.time()
            or not secrets.compare_digest(str(claims.get("nonce", "")), pending["nonce"])
            or not claims.get("sub")):
        app.logger.warning("Google sign-in rejected: ID token failed validation.")
        return None
    return claims


def _create_google_user(conn, *, email, sub, name, tz_name):
    """Insert a verified, passwordless account. Returns (user_id, username) or None."""
    display_name = (name or "").strip()[:50] or _display_name_from_email(email)
    # Nobody knows this value, so password login stays impossible until the person
    # sets a password through the emailed reset link (which flips password_set).
    placeholder_hash = generate_password_hash(secrets.token_urlsafe(48))
    for attempt in range(6):
        suffix = "" if attempt == 0 else str(secrets.randbelow(9000) + 1000)
        username = _username_candidate(email, suffix)
        try:
            row = conn.execute(
                """INSERT INTO users
                       (username, email, password_hash, display_name, timezone,
                        email_verified, newsletter_subscribed, google_sub, password_set)
                   VALUES (%s, %s, %s, %s, %s, TRUE, FALSE, %s, FALSE)
                   RETURNING id""",
                (username, email, placeholder_hash, display_name, tz_name, sub),
            ).fetchone()
            conn.commit()
            return row["id"], username
        except pg_errors.UniqueViolation as exc:
            conn.rollback()
            constraint = exc.diag.constraint_name or ""
            if "email" in constraint or "google_sub" in constraint:
                return None          # a concurrent request created this account first
            # username collided: retry with a numeric suffix
    return None


@app.route("/auth/google/callback")
def google_signin_callback():
    pending = session.pop("google_signin", None)

    if request.args.get("error"):
        return _google_fail("Google sign-in was cancelled. You can try again or use your email and password.")

    state = request.args.get("state", "")
    code = request.args.get("code", "")
    if (not pending or not code
            or not secrets.compare_digest(state, pending.get("state", ""))
            or time.time() - pending.get("ts", 0) > GOOGLE_FLOW_MAX_AGE):
        return _google_fail("That Google sign-in link expired. Please try again.")
    if not _google_signin_configured():
        return _google_fail("Google sign-in isn't available right now. Please use your email and password.")

    ip = throttle.client_ip()
    wait = throttle.check("google_ip", ip, *GOOGLE_SIGNIN_ATTEMPTS)
    if wait:
        return _google_fail(throttle.retry_message(wait))
    throttle.record("google_ip", ip)

    claims = _google_claims(code, pending)
    if claims is None:
        return _google_fail("We couldn't complete Google sign-in. Please try again.")

    email = str(claims.get("email", "")).strip().lower()
    email_verified = claims.get("email_verified") in (True, "true")
    if not email or not email_verified or not _email_is_plausible(email):
        return _google_fail("Google didn't confirm that email address, so we can't use it to sign you in.")
    sub = str(claims["sub"])

    db.ensure_auth_schema()
    conn = db.get_db()
    user_id = username = None
    session_version = 0

    for _ in range(2):   # second pass only if a concurrent request won the insert race
        row = conn.execute(
            """SELECT id, username, email, email_verified, google_sub, session_version
                 FROM users WHERE google_sub = %s""", (sub,)).fetchone()
        by_email = False
        if row is None:
            row = conn.execute(
                """SELECT id, username, email, email_verified, google_sub, session_version
                     FROM users WHERE lower(email) = %s ORDER BY id LIMIT 1""", (email,)).fetchone()
            by_email = row is not None

        if row is not None:
            if by_email:
                if row["google_sub"] and row["google_sub"] != sub:
                    return _google_fail("That email is already linked to a different Google account.")
                if not row["email_verified"]:
                    # Account pre-hijacking guard: someone may have registered this
                    # address with a password they chose. Never merge silently.
                    return _google_fail(
                        "An account for this email already exists but hasn't been verified yet. "
                        "Open the verification email we sent (or log in and choose “Resend "
                        "verification email”), then you can continue with Google."
                    )
            # Verified (or already linked to this very Google identity): sign in.
            same_email = (row["email"] or "").strip().lower() == email
            conn.execute(
                """UPDATE users
                      SET google_sub = COALESCE(google_sub, %s),
                          email_verified = email_verified OR %s
                    WHERE id = %s""",
                (sub, same_email, row["id"]),
            )
            conn.commit()
            user_id, username, session_version = row["id"], row["username"], row["session_version"]
            break

        created = _create_google_user(conn, email=email, sub=sub,
                                      name=claims.get("name"), tz_name=pending.get("tz", "UTC"))
        if created:
            user_id, username = created
            break

    if user_id is None:
        return _google_fail("We couldn't create your account. Please try again.")

    _start_session(user_id, username, session_version)
    return redirect(url_for("dashboard"))


# ---------------------------------------------------------------------------
# Email verification (deferred: never blocks access to the app)
# ---------------------------------------------------------------------------

def _verify_page(state, status=200):
    return make_response(
        render_template("verify_email.html", state=state,
                        logged_in=get_authenticated_user_id() is not None),
        status,
    )


@app.route("/verify-email/<token>")
def verify_email(token):
    status, email = email_service.read_verification_token(token)
    if status == "expired":
        return _verify_page("expired", 410)
    if status != "ok":
        return _verify_page("invalid", 400)

    db.ensure_auth_schema()
    conn = db.get_db()
    row = conn.execute(
        "UPDATE users SET email_verified = TRUE WHERE lower(email) = %s RETURNING id",
        (email,),
    ).fetchone()
    conn.commit()
    if row is None:
        return _verify_page("invalid", 400)
    return _verify_page("ok")


@app.route("/resend-verification", methods=["POST"])
def resend_verification():
    """Resend the verification email: at most 1 per 60 s (and 5 per hour) per user."""
    user_id = get_authenticated_user_id()
    if user_id is None:
        if _is_ajax():
            return _json_error("Please log in first.", "UNAUTHENTICATED", 401)
        return _auth_redirect()

    db.ensure_auth_schema()
    conn = db.get_db()
    row = conn.execute(
        "SELECT email, email_verified FROM users WHERE id = %s", (user_id,)
    ).fetchone()
    if row is None or not row["email"]:
        if _is_ajax():
            return _json_error("No email address on this account.", "NO_EMAIL", 400)
        return _verify_page("invalid", 400)
    if row["email_verified"]:
        if _is_ajax():
            return jsonify({"success": True, "verified": True,
                            "message": "Your email is already verified."})
        return _verify_page("ok")

    wait = max(
        throttle.check("verify_resend_min", str(user_id), *VERIFY_RESEND_MINUTE),
        throttle.check("verify_resend", str(user_id), *VERIFY_RESEND_HOURLY),
    )
    if wait:
        if _is_ajax():
            return _auth_failure("verify_email.html", throttle.retry_message(wait),
                                 "RATE_LIMITED", 429, retry_after=wait)
        response = _verify_page("rate_limited", 429)
        response.headers["Retry-After"] = str(wait)
        return response
    throttle.record("verify_resend_min", str(user_id))
    throttle.record("verify_resend", str(user_id))

    sent = email_service.send_welcome_and_verification_email(row["email"])
    if _is_ajax():
        if not sent:
            return _json_error("Email isn't available right now. Please try again later.",
                               "EMAIL_UNAVAILABLE", 503)
        return jsonify({"success": True, "message": "Verification email sent. Check your inbox."})
    return _verify_page("sent" if sent else "send_failed")


@app.context_processor
def inject_email_state():
    """Lets any template (e.g. the dashboard) call ``email_unverified()``.

    Lazy on purpose: the query only runs where a template actually calls it.
    """
    def email_unverified():
        user_id = get_authenticated_user_id()
        if user_id is None:
            return False
        try:
            db.ensure_auth_schema()
            row = db.get_db().execute(
                "SELECT email, email_verified FROM users WHERE id = %s", (user_id,)
            ).fetchone()
        except Exception:
            db.get_db().rollback()
            return False
        return bool(row and row["email"] and not row["email_verified"])

    return {"email_unverified": email_unverified}


# ---------------------------------------------------------------------------
# Forgot / reset password (1-hour, single-use signed links)
# ---------------------------------------------------------------------------

FORGOT_IP_ATTEMPTS = (10, 60 * 60)      # reset requests per client IP
FORGOT_EMAIL_ATTEMPTS = (3, 60 * 60)    # reset requests per email address
RESET_IP_ATTEMPTS = (10, 60 * 60)       # password submissions per client IP

_FORGOT_MESSAGE = ("If an account exists for that email, we've sent a link to reset your "
                   "password. It expires in 1 hour.")


@app.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    if request.method == "GET":
        return render_template("forgot_password.html")

    db.ensure_auth_schema()
    data = (request.get_json(silent=True) if request.is_json else request.form) or {}
    email = str(data.get("email", "")).strip().lower()
    ctx = {"email": email}

    ip = throttle.client_ip()
    wait = max(
        throttle.check("forgot_ip", ip, *FORGOT_IP_ATTEMPTS),
        throttle.check("forgot_email", email, *FORGOT_EMAIL_ATTEMPTS) if email else 0,
    )
    if wait:
        return _auth_failure("forgot_password.html", throttle.retry_message(wait),
                             "RATE_LIMITED", 429, retry_after=wait, **ctx)
    throttle.record("forgot_ip", ip)
    if email:
        throttle.record("forgot_email", email)  # counted whether or not the account exists

    if not _email_is_plausible(email):
        return _auth_failure("forgot_password.html", "Enter a valid email address.",
                             "VALIDATION_FAILED", 400, **ctx)

    row = db.get_db().execute(
        "SELECT id, password_hash FROM users WHERE lower(email) = %s ORDER BY id LIMIT 1",
        (email,),
    ).fetchone()
    if row is not None:
        email_service.send_password_reset_email(email, row["id"], row["password_hash"])

    # Identical answer whether or not the account exists (no account enumeration).
    if _is_ajax():
        return jsonify({"success": True, "message": _FORGOT_MESSAGE})
    return render_template("forgot_password.html", sent=True, notice=_FORGOT_MESSAGE, email=email)


def _reset_target(token):
    """Validate a reset token. Returns (status, user_row) with status in
    ok | expired | invalid. A link stops working once the password changes."""
    status, user_id, fingerprint = email_service.read_reset_token(token)
    if status != "ok":
        return status, None
    row = db.get_db().execute(
        "SELECT id, password_hash FROM users WHERE id = %s", (user_id,)
    ).fetchone()
    if row is None or email_service.password_fingerprint(row["password_hash"]) != fingerprint:
        return "invalid", None
    return "ok", row


@app.route("/reset-password/<token>", methods=["GET", "POST"])
def reset_password(token):
    db.ensure_auth_schema()
    status, row = _reset_target(token)
    if status != "ok":
        code = 410 if status == "expired" else 400
        if request.method == "POST" and _is_ajax():
            message = ("This link has expired. Request a new one." if status == "expired"
                       else "This link isn't valid anymore. Request a new one.")
            return _json_error(message, "TOKEN_" + status.upper(), code)
        return make_response(render_template("reset_password.html", state=status), code)

    if request.method == "GET":
        return render_template("reset_password.html", state="form")

    data = (request.get_json(silent=True) if request.is_json else request.form) or {}
    password = str(data.get("password", ""))

    ip = throttle.client_ip()
    wait = throttle.check("reset_ip", ip, *RESET_IP_ATTEMPTS)
    if wait:
        return _auth_failure("reset_password.html", throttle.retry_message(wait),
                             "RATE_LIMITED", 429, retry_after=wait, state="form")
    throttle.record("reset_ip", ip)

    if "confirm_password" in data and str(data.get("confirm_password")) != password:
        return _auth_failure("reset_password.html", "Passwords do not match.",
                             "VALIDATION_FAILED", 400, state="form")
    if not _password_is_secure(password):
        return _auth_failure(
            "reset_password.html",
            "Password must contain 12+ characters, uppercase, lowercase, number, and symbol.",
            "VALIDATION_FAILED", 400, state="form")

    conn = db.get_db()
    # Following an emailed link proves control of the address, so mark it verified.
    # Bumping session_version signs the account out everywhere else.
    conn.execute(
        """UPDATE users
              SET password_hash = %s,
                  email_verified = TRUE,
                  password_set = TRUE,
                  session_version = COALESCE(session_version, 0) + 1
            WHERE id = %s""",
        (generate_password_hash(password), row["id"]),
    )
    conn.commit()

    message = "Password updated. Log in with your new password."
    if _is_ajax():
        return jsonify({"success": True, "message": message})
    return render_template("reset_password.html", state="done")


# ---------------------------------------------------------------------------
# Newsletter unsubscribe (signed, no expiry; CSRF-exempt, see protect_state_changes)
# ---------------------------------------------------------------------------

@app.route("/unsubscribe/<token>", methods=["GET", "POST"])
def unsubscribe(token):
    status, email = email_service.read_unsubscribe_token(token)
    if status != "ok":
        return make_response(render_template("unsubscribe.html", state="invalid"), 400)

    # GET only asks for confirmation: mail scanners prefetch links, and a prefetch
    # must not unsubscribe anyone. The POST (button, or a client's one-click) acts.
    if request.method == "GET":
        return render_template("unsubscribe.html", state="confirm", email=email)

    if not _unsubscribe_email(email):
        return make_response(render_template("unsubscribe.html", state="error", email=email), 500)
    return render_template("unsubscribe.html", state="done", email=email)


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    if request.is_json or request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return jsonify({"success": True, "redirect": url_for("login")})
    return redirect(url_for("login"))


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

@app.route("/settings")
def settings():
    user_id = get_authenticated_user_id()
    if user_id is None:
        return _auth_redirect()

    current = settings_store.get_settings(db.get_db(), user_id)
    if current is None:
        session.clear()
        return _auth_redirect()

    return render_template(
        "settings.html",
        settings_data=current,
        settings_defaults=settings_store.defaults(),
        has_password=settings_store.has_password(db.get_db(), user_id),
    )


# ---------------------------------------------------------------------------
# Dashboard
# ---------------------------------------------------------------------------

PRIORITY_LABELS = {1: "high", 2: "medium", 3: "low"}


def _localize_event(row, user_tz, today_str):
    """Attach local start datetime / date label to an events row for display."""
    event = dict(row)
    event["start_dt"] = None
    event["date_str"] = None

    start_raw = str(event["start_time"] or "")
    try:
        if event["is_all_day"]:
            local_date = datetime.strptime(start_raw[:10], "%Y-%m-%d").date()
        else:
            parsed = datetime.fromisoformat(start_raw.replace("Z", "+00:00").replace(" ", "T"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            local = parsed.astimezone(user_tz)
            event["start_dt"] = local
            local_date = local.date()
    except (TypeError, ValueError):
        return event

    if local_date.isoformat() != today_str:
        event["date_str"] = local_date.strftime("%a, %b %d")
    return event


@app.route("/dashboard")
def dashboard():
    user_id = get_authenticated_user_id()
    if user_id is None:
        return _auth_redirect()

    # User-localized datetime calculations
    user_tz = _get_user_timezone(user_id)
    now = datetime.now(user_tz)
    greeting_time = "morning" if now.hour < 12 else "afternoon" if now.hour < 18 else "evening"
    current_date_str = now.strftime("%A, %b %d")
    today_str = now.strftime("%Y-%m-%d")

    start_utc, end_utc = _user_day_utc_bounds(user_id, today_str)
    conn = db.get_db()

    tasks = conn.execute(
        """SELECT * FROM planner_tasks
           WHERE user_id = %s AND is_deleted = 0 AND parent_id IS NULL
           ORDER BY completed ASC,
                    COALESCE(due_date, '9999-12-31') ASC,
                    priority ASC,
                    id ASC""",
        (user_id,),
    ).fetchall()
    task_dicts = [dict(row) for row in tasks]
    for task in task_dicts:
        task["priority_label"] = PRIORITY_LABELS.get(task.get("priority"), "medium")
    active_tasks = [task for task in task_dicts if not task["completed"]]

    # Everything due today or already overdue.
    due_now = [
        task for task in active_tasks
        if task.get("due_date") and task["due_date"] <= today_str
    ]

    upcoming_events = [
        _localize_event(row, user_tz, today_str)
        for row in conn.execute(
            """SELECT id, title, start_time, end_time, is_all_day
               FROM events
              WHERE user_id = %s AND is_deleted = 0
                AND ((is_all_day = 0 AND start_time >= %s)
                     OR (is_all_day = 1 AND end_time > %s))
              ORDER BY start_time ASC LIMIT 10""",
            (user_id, start_utc, today_str),
        ).fetchall()
    ]

    today_events = [
        _localize_event(row, user_tz, today_str)
        for row in conn.execute(
            """SELECT id, title, start_time, end_time, is_all_day
               FROM events
              WHERE user_id = %s AND is_deleted = 0
                AND ((is_all_day = 0 AND start_time >= %s AND start_time < %s)
                     OR (is_all_day = 1 AND start_time <= %s AND end_time > %s))
              ORDER BY is_all_day DESC, start_time ASC""",
            (user_id, start_utc, end_utc, today_str, today_str),
        ).fetchall()
    ]

    focus_today = conn.execute(
        """SELECT COALESCE(SUM(duration_minutes), 0) AS minutes
           FROM focus_sessions
          WHERE user_id = %s AND status = 'completed'
            AND completed_at >= %s AND completed_at < %s""",
        (user_id, start_utc, end_utc),
    ).fetchone()["minutes"]

    total = len(task_dicts)
    completed = sum(1 for task in task_dicts if task["completed"])
    completion_rate = round(completed / total * 100, 1) if total else 0.0
    priority_tasks = sorted(
        active_tasks,
        key=lambda task: (task.get("priority", 2), task.get("due_date") or "9999-12-31", task["id"]),
    )[:5]

    # Workspace data (adaptive schedule canvas, 72h pressure, focus velocity).
    # Additive and failure-tolerant: the classic dashboard values below must still
    # render if this block ever has a problem.
    prefs = settings_store.get_settings(conn, user_id) or {}
    try:
        workspace = dashboard_data.build(
            conn, user_id, user_tz, now, prefs, active_tasks,
            show_events=bool(prefs.get("dashboard_show_events", True)),
        )
    except Exception:
        conn.rollback()
        app.logger.exception("Could not build dashboard workspace data")
        workspace = {"week": [], "timeline": None, "pressure": None, "velocity": None,
                     "readiness": {"connected": False}, "unscheduled": []}
    user_row = _user_row(user_id)
    who = ((user_row["display_name"] if user_row else "") or session.get("username") or "there")
    first_name = str(who).strip().split(" ")[0][:24] or "there"

    # Cycle 4: onboarding walk-in, sample-data banner, live Terra pacing advice.
    # Each piece degrades on its own: a failure here must never take the dashboard down.
    show_onboarding, has_sample, study_mode, terra = False, False, None, None
    try:
        db.ensure_onboarding_schema()
        onb = conn.execute(
            "SELECT onboarding_completed, study_mode FROM users WHERE id = %s", (user_id,)
        ).fetchone()
        show_onboarding = bool(onb) and not onb["onboarding_completed"]
        study_mode = onb["study_mode"] if onb else None
        has_sample = sample_seeder.has_sample_data(conn, user_id)
        if workspace.get("pressure"):
            terra = terra_context.build_terra_context(
                user_id, conn=conn, now=now, workspace=workspace,
                active_tasks=active_tasks, settings=prefs,
            )
    except Exception:
        conn.rollback()
        app.logger.exception("Could not load onboarding/Terra context for the dashboard")

    return render_template(
        "dashboard.html",
        first_name=first_name,
        show_onboarding=show_onboarding,
        has_sample_data=has_sample,
        study_mode=study_mode,
        terra=terra,
        **workspace,
        greeting_time=greeting_time,
        current_date_str=current_date_str,
        today_tasks=due_now,
        next_up_task=priority_tasks[0] if priority_tasks else None,
        tasks_remaining_count=len(active_tasks),
        estimated_workload_mins=sum(task.get("estimated_minutes") or 0 for task in active_tasks),
        upcoming_events=upcoming_events,
        today_events=today_events,
        today_events_count=len(today_events),
        priority_tasks=priority_tasks,
        pending_tasks_count=len(active_tasks),
        today_focus_mins=focus_today,
        current_streak=streaks.calculate_streaks(user_id)["current_streak"],
        completion_rate=completion_rate,
        ai_suggestion_text=_dashboard_suggestion(active_tasks, today_events, focus_today),
    )


@app.route("/terms")
def terms():
    return render_template("terms.html")


@app.route("/privacy")
def privacy():
    return render_template("privacy.html")




@app.route("/favicon.ico")
def favicon():
    return redirect(url_for("static", filename="favicon.ico"), code=301)


@app.route("/contact")
def contact():
    return render_template("contact.html")


@app.route("/subscribe", methods=["POST"])
def subscribe():
    email = str(request.form.get("email", "")).strip().lower()
    target = url_for("home") + "#updates"

    ip = throttle.client_ip()
    wait = throttle.check("newsletter_ip", ip, *NEWSLETTER_ATTEMPTS)
    if wait:
        flash(throttle.retry_message(wait), "error")
        return redirect(target)
    throttle.record("newsletter_ip", ip)

    if not _email_is_plausible(email):
        flash("Please enter a valid email address.", "error")
        return redirect(target)

    if not _subscribe_email(email):
        flash("We couldn't save your subscription. Please try again.", "error")
        return redirect(target)

    flash("Thanks for subscribing! We'll keep you posted.", "success")
    return redirect(target)


@app.route("/api/newsletter", methods=["POST"])
def api_newsletter():
    data = (request.get_json(silent=True) if request.is_json else request.form) or {}
    email = str(data.get("email", "")).strip().lower()

    ip = throttle.client_ip()
    wait = throttle.check("newsletter_ip", ip, *NEWSLETTER_ATTEMPTS)
    if wait:
        response = jsonify({"error": throttle.retry_message(wait), "code": "RATE_LIMITED",
                            "retry_after": wait})
        response.status_code = 429
        response.headers["Retry-After"] = str(wait)
        return response
    throttle.record("newsletter_ip", ip)

    if not _email_is_plausible(email):
        return _json_error("Please enter a valid email address.", "VALIDATION_FAILED", 400)
    if not _subscribe_email(email):
        return _json_error("We couldn't save your subscription. Please try again.",
                           "NEWSLETTER_FAILED", 500)
    return jsonify({"success": True, "message": "You're subscribed."})


# ---------------------------------------------------------------------------
# Calendar page
# ---------------------------------------------------------------------------

@app.route("/calendar")
def calendar_page():
    user_id = get_authenticated_user_id()
    if user_id is None:
        return _auth_redirect()

    user_tz = _get_user_timezone(user_id)
    now = datetime.now(user_tz)
    user_row = _user_row(user_id)
    who = ((user_row["display_name"] if user_row else "") or session.get("username") or "there")

    # The workspace loads events/tasks/connections/stats through /api/calendar/*;
    # the page only needs the student's timezone and today's date to render.
    return render_template(
        "calendar.html",
        tz_name=getattr(user_tz, "key", "UTC"),
        today_date=now.date().isoformat(),
        first_name=str(who).strip().split(" ")[0][:24] or "there",
        gcal_configured=bool(os.environ.get("GOOGLE_CLIENT_ID") and os.environ.get("GOOGLE_CLIENT_SECRET")),
    )

# ---------------------------------------------------------------------------
# Analytics
# ---------------------------------------------------------------------------

@app.route("/analytics")
def analytics_page():
    if get_authenticated_user_id() is None:
        return _auth_redirect()
    return render_template("analytics.html")


@app.route("/api/analytics", methods=["GET"])
@require_auth
def get_analytics_data(user_id):
    conn = db.get_db()
    user_tz = _get_user_timezone(user_id)
    
    tasks = conn.execute(
        """SELECT id, subject, priority, due_date, estimated_minutes, completed, completed_at
           FROM planner_tasks
          WHERE user_id = %s AND is_deleted = 0""",
        (user_id,),
    ).fetchall()
    sessions = conn.execute(
        """SELECT task_id, completed_at, duration_minutes
           FROM focus_sessions
          WHERE user_id = %s AND status = 'completed'""",
        (user_id,),
    ).fetchall()

    today_user = datetime.now(user_tz).date()
    today_iso = today_user.isoformat()
    total = len(tasks)
    completed = sum(1 for task in tasks if task["completed"])
    overdue = sum(
        1 for task in tasks
        if not task["completed"] and task["due_date"] and task["due_date"] < today_iso
    )
    estimated = sum(task["estimated_minutes"] or 0 for task in tasks)
    actual = sum(item["duration_minutes"] or 0 for item in sessions)

    priority_distribution = {"high": 0, "medium": 0, "low": 0}
    subject_breakdown = {}
    actual_by_task = {}
    for item in sessions:
        if item["task_id"] is not None:
            actual_by_task[item["task_id"]] = actual_by_task.get(item["task_id"], 0) + (item["duration_minutes"] or 0)
    for task in tasks:
        priority_distribution[{1: "high", 2: "medium", 3: "low"}.get(task["priority"], "medium")] += 1
        subject = task["subject"] or "General"
        bucket = subject_breakdown.setdefault(subject, {"est_min": 0, "actual_min": 0})
        bucket["est_min"] += task["estimated_minutes"] or 0
        bucket["actual_min"] += actual_by_task.get(task["id"], 0)

    # 7-day trends bucketed according to user's localized date boundary
    trend_dates = []
    trend_completed = []
    trend_focus = []
    
    for offset in range(6, -1, -1):
        day = today_user - timedelta(days=offset)
        start_utc, end_utc = _user_day_utc_bounds(user_id, day)
        
        trend_dates.append(day.strftime("%a"))
        
        trend_completed.append(sum(
            1 for task in tasks
            if task["completed"] and task["completed_at"] and start_utc <= str(task["completed_at"]) < end_utc
        ))
        
        trend_focus.append(sum(
            item["duration_minutes"] or 0
            for item in sessions
            if item["completed_at"] and start_utc <= str(item["completed_at"]) < end_utc
        ))

    payload = {
        "summary": {
            "total_tasks": total,
            "completed_tasks": completed,
            "incomplete_tasks": total - completed,
            "completion_rate": round(completed / total * 100, 1) if total else 0.0,
            "overdue_tasks": overdue,
            "total_estimated_minutes": estimated,
            "total_actual_focus_minutes": actual,
            "streak": streaks.calculate_streaks(user_id)["current_streak"],
        },
        "priority_distribution": priority_distribution,
        "subject_breakdown": subject_breakdown,
        "trends": {"dates": trend_dates, "completed": trend_completed, "focus_minutes": trend_focus},
        "achievements": achievements.get_user_achievements(user_id),
    }
    return jsonify({"success": True, "data": payload})

if __name__ == "__main__":
    app.run(
        debug=os.environ.get("FLASK_DEBUG", "").lower() in {"1", "true", "yes"},
        port=int(os.environ.get("PORT", "5000")),
    )





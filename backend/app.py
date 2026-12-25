import base64
import json
from datetime import datetime, timedelta, timezone
import logging
import re
import os
import secrets
import time
from pathlib import Path
import sys
from urllib.parse import urlencode

import click
import psycopg
import requests
from dotenv import load_dotenv
from flask import (
    Flask,
    abort,
    copy_current_request_context,
    flash,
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
import config
import dashboard_data
import db
import demo
import email_service
import focus
import focus_cockpit
import guide
import health
import analytics_api
import feedback
import intelligence
import rules_api
import onboarding
import password_reset
import planner
import planner_view
import cognitive_api
import energy_api
import safe_json
import sample_seeder
import task_export
import terra_context
import settings_store
import streaks
import throttle
import voice
import weekly_reset
from timezones import clock, day_bounds, user_zone, zone

from api import api_error, json_body, sent_fields, site_url, truthy, wants_json
from auth import (get_authenticated_user_id, has_account, is_guest, outdated, pkce_pair, require_auth, require_auth_page, same_secret,
                  sign_out)
from validator import email_is_plausible


BASE_DIR = Path(__file__).resolve().parent.parent

app = Flask(
    __name__,
    template_folder=BASE_DIR / "templates",
    static_folder=BASE_DIR / "static",
)

logging.getLogger("werkzeug").addFilter(password_reset.hide_links)      # the development server logs every address

app.debug = config.debug()          # Flask would take FLASK_DEBUG at its word
app.secret_key = config.secret_key()
app.permanent_session_lifetime = timedelta(days=30)

app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=config.is_production(),
)

# Register request cleanup. Database schema setup is an explicit deployment
# step (`flask --app app init-db`), not an import-time side effect.
db.init_app(app)
ai_metrics.init_app(app)


@app.cli.command("init-db")
def init_db_command():
    """Create the PostgreSQL schema and seed canonical achievements. Exit code 75: the database can't be reached now.

    start.sh runs this before the server, so it is also the moment to delete old demo accounts (all, if the demo is off)."""
    try:
        db.init_db()
    except psycopg.Error as exc:
        if not db.unreachable(exc):
            raise
        click.echo(f"The database can't be reached: {exc}", err=True)
        raise SystemExit(75) from None
    print("Syllabix PostgreSQL schema initialized.")
    try:
        demo.cleanup_demo_users(demo.DEMO_HOURS if config.demo_enabled() else 0)
    except psycopg.Error:                       # no reason not to start
        app.logger.warning("Old demo accounts stay for now", exc_info=True)


@app.cli.command("cleanup-demo")
@click.option("--max-age-hours", type=click.IntRange(min=0), default=demo.DEMO_HOURS, show_default=True,
              help="Younger ones stay. With less than the default, demos end that are still in use; 0 ends all.")
def cleanup_demo_command(max_age_hours):
    """Delete the accounts of the guest demo that are over, with everything in them. Never touches a student's account.

    The server does this by itself when it starts and whenever somebody starts a demo."""
    print(f"Deleted demo accounts: {demo.cleanup_demo_users(max_age_hours)}")


@app.cli.command("seed-demo")
@click.argument("email", default="demo@example.com")
@click.option("--mode", type=click.Choice(db.STUDY_MODES), default="balanced", show_default=True, help="The study mode.")
@click.option("--timezone", "tz_name", default="America/New_York", show_default=True, help="For a new account.")
@click.option("--fresh", is_flag=True, help="Replace the sample data an account has by a semester around today.")
def seed_demo_command(email, mode, tz_name, fresh):
    """Fill an account with a sample semester, and create it if there is none with this EMAIL.

    Creates the tables too when the database is empty. A second run changes nothing. An existing
    account keeps its password and everything that is not sample data.
    """
    email = email.strip().lower()
    if not email_is_plausible(email):
        raise click.BadParameter("not an e-mail address", param_hint="EMAIL")
    if zone(tz_name, None) is None:
        raise click.BadParameter("not a known time zone", param_hint="--timezone")
    db.init_db()
    with db.get_pool().connection() as conn:
        user = conn.execute("SELECT id FROM users WHERE lower(email) = %s", (email,)).fetchone()
        if user is None:
            password = f"Aa1-{secrets.token_urlsafe(12)}"
            user = conn.execute(
                """INSERT INTO users (username, email, password_hash, display_name, timezone, email_verified)
                   VALUES (%s, %s, %s, %s, %s, TRUE) RETURNING id""",
                (_username_candidate(email, f"-{secrets.token_hex(3)}"), email, generate_password_hash(password),
                 _display_name_from_email(email), tz_name)).fetchone()
            conn.commit()
            click.echo(f"New account {email}, password {password} (shown only this once).")
        if sample_seeder.has_sample_data(conn, user["id"]) and not fresh:
            click.echo(f"{email} has sample data already: nothing changed. --fresh replaces it by a semester around today.")
            return
        sample_seeder.clear_sample_data(user["id"], conn=conn)
        done = sample_seeder.seed_sample_week(user["id"], mode, conn=conn, semester=True)
        conn.execute("UPDATE users SET study_mode = %s, onboarding_completed = TRUE WHERE id = %s", (mode, user["id"]))
    click.echo(f"Sample semester for {email}: " + ", ".join(
        f"{done[key]} {key.replace('_', ' ')}" for key in ("tasks", "events", "focus_sessions", "rules")) + ".")


app.register_blueprint(planner.planner_bp)
app.register_blueprint(calendar_sync.calendar_bp)
app.register_blueprint(calendar_hub.calendar_hub_bp)
app.register_blueprint(calendar_hub.calendar_feed_bp)
app.register_blueprint(ai.ai_bp)
app.register_blueprint(voice.voice_bp)
app.register_blueprint(focus.focus_bp)
app.register_blueprint(focus_cockpit.focus_cockpit_bp)
app.register_blueprint(analytics_api.analytics_bp)
app.register_blueprint(settings_store.settings_bp)
app.register_blueprint(onboarding.onboarding_bp)
app.register_blueprint(intelligence.intelligence_bp)
app.register_blueprint(rules_api.rules_bp)
app.register_blueprint(planner_view.planner_view_bp)
app.register_blueprint(task_export.task_export_bp)
app.register_blueprint(cognitive_api.cognitive_bp)
app.register_blueprint(energy_api.energy_bp)
app.register_blueprint(guide.guide_bp)
app.register_blueprint(feedback.feedback_bp)
app.register_blueprint(weekly_reset.weekly_reset_bp)
app.register_blueprint(health.health_bp)

# 25 MB cap for syllabus PDF uploads (the ingest service enforces 10 MB per PDF); JSON gets less (below).
app.config.setdefault("MAX_CONTENT_LENGTH", 25 * 1024 * 1024)


@app.context_processor
def inject_csrf_token():
    return {"csrf_token": csrf_token, "demo_enabled": config.demo_enabled}


_NAV_SECTIONS = (
    ("/dashboard", "dashboard"),
    ("/settings", "settings"),
    ("/planner", "planner"),
    ("/calendar", "calendar"),
    ("/ai", "ai"),
    ("/study", "focus"),
    ("/focus", "focus"),
    ("/analytics", "analytics"),
    ("/docs", "docs"),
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
    return clock(value, use_24h)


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
def bring_schema_up_to_date():
    """Lazy migrations, once per process, BEFORE this request opens its own DB connection
    (see db._bring_up for why the order matters)."""
    if request.endpoint not in ("static", "health.healthz"):
        db.ensure_schema()


@app.before_request
def protect_state_changes():
    if request.is_json:
        request.json_module, request.max_content_length = safe_json, safe_json.MAX_BYTES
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
        supplied = json_body().get("csrf_token")

    if not same_secret(supplied, expected):
        if wants_json():
            return outdated("This page is out of date. Reload it, then try again.", "CSRF_FAILED", 403)
        if request.endpoint == "logout" and get_authenticated_user_id() is None:
            return redirect(url_for("login"))                       # signed out in another tab: that was all they wanted
        if request.endpoint == "start_demo" and get_authenticated_user_id() is not None:
            return redirect(url_for("planner.planner_index"))       # an old page, from the back button: the demo is running already
        flash("Your form expired. Please try again.")
        if request.endpoint == "start_demo":
            return redirect(url_for("login"))                       # says so next to a button that works
        fallback = "dashboard" if get_authenticated_user_id() is not None else "login"
        return redirect(request.referrer or url_for(fallback))
    return None


@app.before_request
def keep_guests_in_the_demo():
    refused = demo.refusal()
    if refused is None:
        return None
    message, code, status = refused
    if wants_json():
        return api_error(message, code, status)
    return render_template("error.html", code=status, title=_ERROR_COPY[status][0], message=message), status


@app.after_request
def add_security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    if request.endpoint == "reset_password":            # the address of this page is a key to the account
        response.headers["Referrer-Policy"] = "no-referrer"
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault(
        "Content-Security-Policy",
        "frame-ancestors 'none'; object-src 'none'; base-uri 'self'",
    )
    if config.is_production():
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    return response


# ---------------------------------------------------------------------------
# Error handlers
# ---------------------------------------------------------------------------

_ERROR_COPY = {
    400: ("That didn't work", "Something in this request isn't valid. Head back and try again."),
    404: ("Page not found", "That page doesn't exist or has moved. Check the address, or head back and pick up where you left off."),
    403: ("Access denied", "You don't have permission to open this page."),
    405: ("That didn't work", "This page can't be used that way. Head back and try again."),
    429: ("Slow down a little", "You're making requests faster than we can keep up with. Wait a moment and try again."),
    500: ("Something went wrong", "That one's on us. Your work is safe. Try again in a moment, and tell us if it keeps happening."),
    503: ("Back in a moment", "We can't reach our database right now. Your work is safe. Try again in a few seconds."),
}


def _error_page(code, name=None):
    title, message = _ERROR_COPY.get(code) or _ERROR_COPY[500 if code >= 500 else 404]
    if code not in _ERROR_COPY and name:
        title = name
    return render_template("error.html", code=code, title=title, message=message)


@app.errorhandler(404)
def not_found(e):
    if wants_json():
        return api_error("Not found.", "NOT_FOUND", 404)
    return _error_page(404), 404


@app.errorhandler(Exception)
def handle_unexpected_error(e):
    # Let Flask answer normal HTTP errors (405, 413, ...) with the right status
    # instead of turning them into a generic 500.
    if isinstance(e, HTTPException):
        if wants_json():
            return api_error(e.description, e.name.upper().replace(" ", "_"), e.code)
        return _error_page(e.code or 500, e.name), (e.code or 500)

    if isinstance(e, psycopg.DataError):
        # A value PostgreSQL can't hold: a number or a date out of range, a NUL character in a form or an address.
        app.logger.warning("Refused a value that can't be stored", exc_info=True)
        if wants_json():
            return api_error("One of the values isn't valid.", "INVALID_VALUE", 400)
        return _error_page(400), 400

    if db.unreachable(e):
        app.logger.warning("The database can't be reached: %s", str(e).strip().split("\n")[0])
        answer = make_response(api_error(_ERROR_COPY[503][1], "DATABASE_UNAVAILABLE", 503) if wants_json() else (_error_page(503), 503))
        answer.headers["Retry-After"] = "5"
        return answer

    app.logger.exception("Unexpected error")
    if wants_json():
        return api_error("An unexpected error occurred.", "UNEXPECTED_ERROR", 500)
    return _error_page(500), 500


def _dashboard_suggestion(next_task, today_events_count, focus_today):
    if not next_task and not today_events_count:
        return "Your plan is clear right now. Add a task or schedule a focus block when you are ready."
    if next_task:
        if focus_today == 0:
            return f"Start with {next_task['title']} and log one focused session before switching tasks."
        return f"Keep momentum by moving next to {next_task['title']} while your focus streak is warm."
    return "Your task list is light today. Protect your calendar commitments and use open time for review."


# ---------------------------------------------------------------------------
# Public / auth routes
# ---------------------------------------------------------------------------

@app.route("/")
def home():
    if has_account():
        return redirect(url_for("dashboard"))
    return render_template("home.html")


@app.route("/about")
def about():
    return render_template("about.html")


# ---------------------------------------------------------------------------
# Auth helpers (rate limits, error responses, generated usernames)
# ---------------------------------------------------------------------------

# (max attempts, window in seconds)
LOGIN_ID_FAILURES = (8, 15 * 60)       # failed logins per email/username
LOGIN_IP_FAILURES = (25, 15 * 60)      # failed logins per client IP
SIGNUP_ATTEMPTS = (15, 60 * 60)        # sign-up attempts per client IP
NEWSLETTER_ATTEMPTS = (10, 60 * 60)    # newsletter sign-ups per client IP

# Burned on unknown accounts so response time doesn't reveal which emails exist.
_DUMMY_PASSWORD_HASH = generate_password_hash("syllabix-dummy-password")

_PASSWORD_RULE = "Password must contain 12+ characters, uppercase, lowercase, number, and symbol."


def _auth_failure(template, message, code, status, *, retry_after=None, **context):
    """Answer a failed auth attempt.

    XHR/JSON clients get JSON. Plain form posts re-render the page with an
    inline error and the user's input preserved (no flash + redirect).
    """
    if wants_json():
        extra = {"retry_after": retry_after} if retry_after else {}
        response = make_response(api_error(message, code, status, **extra))
    else:
        response = make_response(render_template(template, error=message, **context), status)
    if retry_after:
        response.headers["Retry-After"] = str(retry_after)
    return response


def _start_session(user_id, username, session_version=0):
    """Sign a browser in. Rotating the CSRF token on login prevents fixation. A demo that was open in it ends here."""
    demo.leave()
    sign_out()
    session.permanent = True
    session["user_id"] = user_id
    session["username"] = username
    session["sv"] = session_version or 0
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


# ---------------------------------------------------------------------------
# The guest demo (its rules are in demo.py)
# ---------------------------------------------------------------------------

@app.route("/demo", methods=["GET", "POST"])
def start_demo():
    if not config.demo_enabled():
        abort(404)
    if request.method == "GET":
        return redirect(url_for("login"))                   # where the button is: opening an address must not make accounts
    if get_authenticated_user_id() is None:                 # otherwise the demo goes on, and an account of one's own even more so
        wait = demo.wait()
        if wait:
            return _auth_failure("login.html", throttle.retry_message(wait, "The demo is in great demand right now"),
                                 "RATE_LIMITED", 429, retry_after=wait, google_signin_url=_google_signin_url())
        _start_session(*demo.create(db.get_db(), str(sent_fields().get("timezone", "")).strip()))
        session["demo"], session.permanent = True, False    # gone when the browser is closed
    if wants_json():
        return jsonify({"success": True, "redirect": url_for("planner.planner_index")})
    return redirect(url_for("planner.planner_index"))


@app.route("/demo/exit", methods=["POST"])
def exit_demo():
    demo.leave()
    if wants_json():
        return jsonify({"success": True, "redirect": url_for("home")})
    return redirect(url_for("home"))


@app.route("/signup", methods=["GET", "POST"])
def signup():
    if has_account():
        return redirect(url_for("dashboard"))

    if request.method == "GET":
        return render_template("signup.html", google_signin_url=_google_signin_url())

    data = sent_fields()
    email = str(data.get("email", "")).strip().lower()
    password = str(data.get("password", ""))
    newsletter = truthy(data.get("newsletter"))
    tz_name = str(zone(str(data.get("timezone", "UTC")).strip(), "UTC"))
    # Legacy API clients may still send a username; the web form does not.
    legacy_username = str(data.get("username", "")).strip()
    ctx = {"email": email, "newsletter": newsletter,
           "google_signin_url": _google_signin_url()}

    wait = throttle.acquire(("signup_ip", throttle.client_ip(), *SIGNUP_ATTEMPTS))
    if wait:
        return _auth_failure("signup.html", throttle.retry_message(wait),
                             "RATE_LIMITED", 429, retry_after=wait, **ctx)

    if not email or not password:
        error = ("Please fill in all fields.", "VALIDATION_FAILED")
    elif not email_is_plausible(email):
        error = ("Please enter a valid email address.", "VALIDATION_FAILED")
    elif len(legacy_username) > 50:
        error = ("Username must be 50 characters or fewer.", "VALIDATION_FAILED")
    elif "confirm_password" in data and str(data.get("confirm_password")) != password:
        error = ("Passwords do not match.", "VALIDATION_FAILED")
    elif not settings_store.password_is_secure(password):
        error = (_PASSWORD_RULE, "VALIDATION_FAILED")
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

    if wants_json():
        return jsonify({"success": True, "redirect": url_for("dashboard")})
    return redirect(url_for("dashboard"))


@app.route("/login", methods=["GET", "POST"])
def login():
    if has_account():
        return redirect(url_for("dashboard"))

    if request.method == "GET":
        return render_template("login.html", google_signin_url=_google_signin_url())

    data = sent_fields()
    # The form sends "email". Legacy clients send "username"; both still work.
    identifier = str(data.get("email") or data.get("username") or "").strip()
    password = str(data.get("password", ""))
    ctx = {"email": identifier, "google_signin_url": _google_signin_url()}

    # Only failures count, but the account's slot is taken before the password is checked: guesses that arrive
    # together must not all pass.
    ip = throttle.client_ip()
    wait = throttle.check("login_ip", ip, *LOGIN_IP_FAILURES)
    if identifier and not wait:
        wait = throttle.acquire(("login_id", identifier, *LOGIN_ID_FAILURES))
    if wait:
        return _auth_failure("login.html", throttle.retry_message(wait),
                             "RATE_LIMITED", 429, retry_after=wait, **ctx)

    conn = db.get_db()
    row = None
    if identifier:
        if "@" in identifier:
            row = conn.execute(
                """SELECT id, username, password_hash, session_version FROM users
                    WHERE lower(email) = %s AND NOT is_demo ORDER BY id LIMIT 1""",
                (identifier.lower(),),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT id, username, password_hash, session_version FROM users WHERE username = %s AND NOT is_demo",
                (identifier,),
            ).fetchone()

    password_ok = check_password_hash(row["password_hash"] if row else _DUMMY_PASSWORD_HASH, password)
    if not identifier or not password or not row or not password_ok:
        throttle.record("login_ip", ip)
        return _auth_failure("login.html", "Invalid email or password.",
                             "INVALID_CREDENTIALS", 401, **ctx)

    throttle.release("login_id", identifier)
    _start_session(row["id"], row["username"], row["session_version"])

    if wants_json():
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


def _google_signin_url():
    """URL for the "Continue with Google" button, or None when not configured."""
    return url_for("google_signin") if config.google_client().configured else None


def _google_redirect_uri():
    return config.google_signin_redirect_uri() or f"{site_url()}/auth/google/callback"


def _google_fail(message):
    """Back to /login with the reason shown inline (login.html renders flashes)."""
    flash(message)
    return redirect(url_for("login"))


@app.route("/auth/google")
def google_signin():
    if has_account():
        return redirect(url_for("dashboard"))
    if not config.google_client().configured:
        return _google_fail("Google sign-in isn't available right now. Please use your email and password.")

    state = secrets.token_urlsafe(24)
    nonce = secrets.token_urlsafe(24)
    verifier, challenge = pkce_pair()
    session["google_signin"] = {
        "state": state, "nonce": nonce, "verifier": verifier,
        "tz": str(zone(request.args.get("tz", "UTC").strip(), "UTC")), "ts": int(time.time()),
    }

    params = {
        "client_id": config.google_client().client_id,
        "redirect_uri": _google_redirect_uri(),
        "response_type": "code",
        "scope": "openid email profile",     # identity only; Calendar has its own consent
        "state": state,
        "nonce": nonce,
        "code_challenge": challenge,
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
                **config.google_client()._asdict(),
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
        expires = int(claims.get("exp", 0))
    except (requests.RequestException, ValueError, IndexError, KeyError, TypeError, AttributeError):
        app.logger.warning("Google sign-in token exchange failed.", exc_info=True)
        return None

    client_id = config.google_client().client_id
    aud = claims.get("aud")
    audience_ok = aud == client_id or (isinstance(aud, list) and client_id in aud)
    if (claims.get("iss") not in GOOGLE_ISSUERS or not audience_ok
            or expires < time.time()
            or not same_secret(claims.get("nonce"), pending["nonce"])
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
            or not same_secret(state, pending.get("state"))
            or time.time() - pending.get("ts", 0) > GOOGLE_FLOW_MAX_AGE):
        return _google_fail("That Google sign-in link expired. Please try again.")
    if not config.google_client().configured:
        return _google_fail("Google sign-in isn't available right now. Please use your email and password.")

    wait = throttle.acquire(("google_ip", throttle.client_ip(), *GOOGLE_SIGNIN_ATTEMPTS))
    if wait:
        return _google_fail(throttle.retry_message(wait))

    claims = _google_claims(code, pending)
    if claims is None:
        return _google_fail("We couldn't complete Google sign-in. Please try again.")

    email = str(claims.get("email", "")).strip().lower()
    email_verified = claims.get("email_verified") in (True, "true")
    if not email or not email_verified or not email_is_plausible(email):
        return _google_fail("Google didn't confirm that email address, so we can't use it to sign you in.")
    sub = str(claims["sub"])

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
                        logged_in=has_account()),
        status,
    )


@app.route("/verify-email/<token>")
def verify_email(token):
    status, email = email_service.read_verification_token(token)
    if status == "expired":
        return _verify_page("expired", 410)
    if status != "ok":
        return _verify_page("invalid", 400)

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
        if wants_json():
            return api_error("Please log in first.", "UNAUTHENTICATED", 401)
        return redirect(url_for("login"))

    conn = db.get_db()
    row = conn.execute(
        "SELECT email, email_verified FROM users WHERE id = %s", (user_id,)
    ).fetchone()
    if row is None or not row["email"]:
        if wants_json():
            return api_error("No email address on this account.", "NO_EMAIL", 400)
        return _verify_page("invalid", 400)
    if row["email_verified"]:
        if wants_json():
            return jsonify({"success": True, "verified": True,
                            "message": "Your email is already verified."})
        return _verify_page("ok")

    wait = email_service.verification_wait(user_id)
    if wait:
        if wants_json():
            return _auth_failure("verify_email.html", throttle.retry_message(wait),
                                 "RATE_LIMITED", 429, retry_after=wait)
        response = _verify_page("rate_limited", 429)
        response.headers["Retry-After"] = str(wait)
        return response

    sent = email_service.send_verification_email(row["email"])
    if wants_json():
        if not sent:
            return api_error("Email isn't available right now. Please try again later.",
                             "EMAIL_UNAVAILABLE", 503)
        return jsonify({"success": True, "message": "Verification email sent. Check your inbox."})
    return _verify_page("sent" if sent else "send_failed")


@app.context_processor
def inject_email_state():
    """Lets any template (e.g. the dashboard) call ``email_unverified()``: the address that waits to be confirmed, or "".

    Lazy on purpose: the query only runs where a template actually calls it.
    """
    def email_unverified():
        user_id = get_authenticated_user_id()
        if user_id is None or is_guest():
            return ""
        try:
            row = db.get_db().execute(
                "SELECT email, email_verified FROM users WHERE id = %s", (user_id,)
            ).fetchone()
        except Exception:
            db.get_db().rollback()
            return ""
        return row["email"] or "" if row and not row["email_verified"] else ""

    return {"email_unverified": email_unverified}


@app.route("/restore-address/<token>", methods=["GET", "POST"])
def restore_address(token):
    """“This wasn't me”, from the notice that an account has a new address (email_service.send_address_changed_email). It went to
    the old one, which had been confirmed. Puts that back, signs out every device and leads on to a new password."""
    status, was = email_service.read_restore_token(token)
    if status != "ok":
        return make_response(render_template("restore_address.html", state=status), 410 if status == "expired" else 400)
    if request.method == "GET":             # mail scanners follow links, and that must not change anything
        return render_template("restore_address.html", state="confirm", email=was["email"])

    conn = db.get_db()
    try:
        found = conn.execute(
            """UPDATE users SET email = %s, email_verified = TRUE, session_version = COALESCE(session_version, 0) + 1
                WHERE id = %s RETURNING id""", (was["email"], was["id"])).fetchone()
    except pg_errors.UniqueViolation:       # by now the address belongs to another account
        found = None
    if found is None:
        conn.rollback()
        return make_response(render_template("restore_address.html", state="invalid"), 400)
    password_reset.withdraw(conn, was["id"])            # links that went to the other address
    way_in = password_reset.issue(conn, was["email"])
    conn.commit()
    return redirect(url_for("reset_password", token=way_in))


# ---------------------------------------------------------------------------
# Forgot / reset password (single-use links; their tokens: password_reset.py)
# ---------------------------------------------------------------------------

FORGOT_IP_ATTEMPTS = (10, 60 * 60)      # reset requests per client IP
FORGOT_EMAIL_ATTEMPTS = (3, 60 * 60)    # reset requests per email address
RESET_IP_ATTEMPTS = (10, 60 * 60)       # password submissions per client IP
RESET_EMAIL_ATTEMPTS = (10, 60 * 60)    # password submissions per account's email address

_FORGOT_MESSAGE = ("If an account exists for that email, we've sent a link to reset your "
                   f"password. It expires in {password_reset.MINUTES} minutes.")


@app.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    if request.method == "GET":
        return render_template("forgot_password.html")

    data = sent_fields()
    email = str(data.get("email", "")).strip().lower()
    ctx = {"email": email}

    limits = [("forgot_ip", throttle.client_ip(), *FORGOT_IP_ATTEMPTS)]
    if email:
        limits.append(("forgot_email", email, *FORGOT_EMAIL_ATTEMPTS))  # whether or not the account exists
    wait = throttle.acquire(*limits)
    if wait:
        return _auth_failure("forgot_password.html", throttle.retry_message(wait),
                             "RATE_LIMITED", 429, retry_after=wait, **ctx)

    if not email_is_plausible(email):
        return _auth_failure("forgot_password.html", "Enter a valid email address.",
                             "VALIDATION_FAILED", 400, **ctx)

    demo.leave()                # whoever asks has an account of their own, and no mail is ever sent out of a demo

    @copy_current_request_context
    def mail_a_link():
        conn = db.get_db()
        token = password_reset.issue(conn, email)
        conn.commit()
        if token:
            email_service.send_password_reset_email(email, token)

    # Nobody has looked yet whether the account exists, so neither the answer nor the time it takes can tell.
    email_service.run_in_background("password-reset", mail_a_link)
    if wants_json():
        return jsonify({"success": True, "message": _FORGOT_MESSAGE})
    return render_template("forgot_password.html", sent=True, notice=_FORGOT_MESSAGE, email=email)


def _refuse_reset_link(status):
    """``status`` is "expired" or "invalid"."""
    code = 410 if status == "expired" else 400
    if request.method == "POST" and wants_json():
        message = ("This link has expired. Request a new one." if status == "expired"
                   else "This link isn't valid anymore. Request a new one.")
        return api_error(message, "TOKEN_" + status.upper(), code)
    return make_response(render_template("reset_password.html", state=status, minutes=password_reset.MINUTES), code)


@app.route("/reset-password/<token>", methods=["GET", "POST"])
def reset_password(token):
    def failure(message, code, status, **extra):
        return _auth_failure("reset_password.html", message, code, status, state="form", **extra)

    if request.method == "POST":
        wait = throttle.acquire(("reset_ip", throttle.client_ip(), *RESET_IP_ATTEMPTS))
        if wait:
            return failure(throttle.retry_message(wait), "RATE_LIMITED", 429, retry_after=wait)

    conn = db.get_db()
    status, user = password_reset.find(conn, token)
    if status != "ok":
        return _refuse_reset_link(status)
    if request.method == "GET":
        return render_template("reset_password.html", state="form")

    wait = throttle.acquire(("reset_email", user["email"], *RESET_EMAIL_ATTEMPTS))
    if wait:
        return failure(throttle.retry_message(wait), "RATE_LIMITED", 429, retry_after=wait)

    data = sent_fields()
    password = str(data.get("password", ""))
    if "confirm_password" in data and str(data.get("confirm_password")) != password:
        return failure("Passwords do not match.", "VALIDATION_FAILED", 400)
    if not settings_store.password_is_secure(password):
        return failure(_PASSWORD_RULE, "VALIDATION_FAILED", 400)

    if not password_reset.redeem(conn, user["id"], token, generate_password_hash(password)):
        conn.rollback()
        return _refuse_reset_link("invalid")
    conn.commit()

    message = "Password updated. Log in with your new password."
    if wants_json():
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
    demo.leave()
    session.clear()
    if wants_json():
        return jsonify({"success": True, "redirect": url_for("login")})
    return redirect(url_for("login"))


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

@app.route("/settings")
@require_auth_page
def settings(user_id):
    current = settings_store.get_settings(db.get_db(), user_id)
    if current is None:
        session.clear()
        return redirect(url_for("login"))

    return render_template(
        "settings.html",
        settings_data=current,
        has_password=settings_store.has_password(db.get_db(), user_id),
    )


# ---------------------------------------------------------------------------
# Dashboard
# ---------------------------------------------------------------------------

@app.route("/dashboard")
@require_auth_page
def dashboard(user_id):
    # User-localized datetime calculations
    conn = db.get_db()
    prefs = settings_store.get_settings(conn, user_id) or {}
    user_tz = zone(prefs.get("timezone"), timezone.utc)
    now = datetime.now(user_tz)
    greeting_time = "morning" if now.hour < 12 else "afternoon" if now.hour < 18 else "evening"
    current_date_str = now.strftime("%A, %b %d")
    today_str = now.strftime("%Y-%m-%d")

    start_utc, end_utc = day_bounds(now.date(), user_tz)

    tasks = conn.execute(
        """SELECT * FROM planner_tasks
           WHERE user_id = %s AND is_deleted = 0 AND parent_id IS NULL
           ORDER BY completed ASC,
                    COALESCE(due_date, '9999-12-31') ASC,
                    priority ASC,
                    id ASC""",
        (user_id,),
    ).fetchall()
    active_tasks = [dict(task) for task in tasks if not task["completed"]]

    focus_today = conn.execute(
        """SELECT COALESCE(SUM(duration_minutes), 0) AS minutes
           FROM focus_sessions
          WHERE user_id = %s AND status = 'completed'
            AND completed_at >= %s AND completed_at < %s""",
        (user_id, start_utc, end_utc),
    ).fetchone()["minutes"]

    total = len(tasks)
    completed = total - len(active_tasks)
    completion_rate = round(completed / total * 100, 1) if total else 0.0
    next_up_task = min(
        active_tasks, default=None,
        key=lambda task: (task.get("priority", 2), task.get("due_date") or "9999-12-31", task["id"]),
    )

    # Workspace data (adaptive schedule canvas, 72h pressure, focus velocity).
    # Additive and failure-tolerant: the classic dashboard values below must still
    # render if this block ever has a problem.
    try:
        workspace = dashboard_data.build(conn, user_id, user_tz, now, prefs, active_tasks)
    except Exception:
        conn.rollback()
        app.logger.exception("Could not build dashboard workspace data")
        workspace = {"week": [], "pressure": None, "velocity": None, "unscheduled": [], "waiting": []}
    today_events_count = workspace["week"][0]["event_count"] if workspace["week"] else 0
    who = prefs.get("display_name") or session.get("username") or "there"
    first_name = str(who).strip().split(" ")[0][:24] or "there"

    energy = None
    try:
        energy = energy_api.card(conn, user_id, now)
    except Exception:
        conn.rollback()
        app.logger.exception("Could not read today's energy for the dashboard")

    # Cycle 4: welcome steps, sample-data banner, live Terra pacing advice.
    # Each piece degrades on its own: a failure here must never take the dashboard down.
    show_onboarding, has_sample, study_mode, terra = False, False, None, None
    try:
        onb = conn.execute(
            "SELECT onboarding_completed, study_mode FROM users WHERE id = %s", (user_id,)
        ).fetchone()
        show_onboarding = bool(onb) and not onb["onboarding_completed"]
        study_mode = onb["study_mode"] if onb else None
        has_sample = sample_seeder.has_sample_data(conn, user_id)
        if workspace.get("pressure"):
            terra = terra_context.build_terra_context(
                user_id, conn=conn, now=now, workspace=workspace,
                active_tasks=active_tasks, settings=prefs, energy=energy and energy["level"],
            )
    except Exception:
        conn.rollback()
        app.logger.exception("Could not load onboarding/Terra context for the dashboard")

    reset_card = None
    try:
        reset_card = None if show_onboarding else weekly_reset.card(conn, user_id, now, prefs)
    except Exception:
        conn.rollback()
        app.logger.exception("Could not prepare the weekly reset for the dashboard")

    return render_template(
        "dashboard.html",
        reset=reset_card,
        energy=energy,
        bar=planner_view.bar_context(conn, user_id),
        today=today_str,
        first_name=first_name,
        show_onboarding=show_onboarding,
        first_rule=guide.RULES[0],
        has_sample_data=has_sample,
        study_mode=study_mode,
        terra=terra,
        **workspace,
        greeting_time=greeting_time,
        current_date_str=current_date_str,
        next_up_task=next_up_task,
        estimated_workload_mins=sum(task.get("estimated_minutes") or 0 for task in active_tasks),
        today_events_count=today_events_count,
        pending_tasks_count=len(active_tasks),
        today_focus_mins=focus_today,
        current_streak=streaks.calculate_streaks(user_id)["current_streak"],
        completion_rate=completion_rate,
        ai_suggestion_text=_dashboard_suggestion(next_up_task, today_events_count, focus_today),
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

    wait = throttle.acquire(("newsletter_ip", throttle.client_ip(), *NEWSLETTER_ATTEMPTS))
    if wait:
        flash(throttle.retry_message(wait), "error")
        return redirect(target)

    if not email_is_plausible(email):
        flash("Please enter a valid email address.", "error")
        return redirect(target)

    if not _subscribe_email(email):
        flash("We couldn't save your subscription. Please try again.", "error")
        return redirect(target)

    flash("Thanks for subscribing! We'll keep you posted.", "success")
    return redirect(target)


@app.route("/api/newsletter", methods=["POST"])
def api_newsletter():
    data = sent_fields()
    email = str(data.get("email", "")).strip().lower()

    wait = throttle.acquire(("newsletter_ip", throttle.client_ip(), *NEWSLETTER_ATTEMPTS))
    if wait:
        return throttle.refusal(wait)

    if not email_is_plausible(email):
        return api_error("Please enter a valid email address.", "VALIDATION_FAILED", 400)
    if not _subscribe_email(email):
        return api_error("We couldn't save your subscription. Please try again.",
                         "NEWSLETTER_FAILED", 500)
    return jsonify({"success": True, "message": "You're subscribed."})


# ---------------------------------------------------------------------------
# Calendar page
# ---------------------------------------------------------------------------

@app.route("/calendar")
@require_auth_page
def calendar_page(user_id):
    user_tz = user_zone(db.get_db(), user_id)
    now = datetime.now(user_tz)

    # The workspace loads events/tasks/connections/stats through /api/calendar/*;
    # the page only needs the student's timezone and today's date to render.
    return render_template(
        "calendar.html",
        tz_name=getattr(user_tz, "key", "UTC"),
        today_date=now.date().isoformat(),
        gcal_configured=config.google_client().configured,
    )


# ---------------------------------------------------------------------------
# Analytics
# ---------------------------------------------------------------------------

@app.route("/analytics")
@require_auth_page
def analytics_page(user_id):
    return render_template("analytics.html")


@app.route("/api/analytics", methods=["GET"])
@require_auth
def get_analytics_data(user_id):
    conn = db.get_db()
    user_tz = user_zone(conn, user_id)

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
        start_utc, end_utc = day_bounds(day, user_tz)
        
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
    app.run(debug=config.debug(), port=config.port())

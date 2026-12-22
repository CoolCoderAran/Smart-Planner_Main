"""User settings: schema, validation, persistence and the /api/settings routes.

Design
------
* Account-level values that already had their own columns (display name,
  email, timezone, default focus/break length, AI tone) stay in those columns.
* Everything else lives in ``users.preferences`` (JSONB), validated against the
  ``PREFERENCES`` schema below, so adding a setting means adding one schema
  entry instead of a migration.
* The browser never decides what is valid: every key goes through ``_coerce``.
"""

import csv
import io
import json
import re
from datetime import datetime, timezone

from flask import Blueprint, Response, current_app, g, jsonify, request, session
from psycopg.errors import UniqueViolation
from werkzeug.security import check_password_hash, generate_password_hash

import db
import email_service
import throttle
from auth import get_authenticated_user_id, require_auth
from timezones import zone

settings_bp = Blueprint("settings_api", __name__)

TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
EMAIL_TAKEN = "That email is already used by another account."
PASSWORD_FAILURES = (8, 15 * 60)        # wrong current passwords per account

# "obsidian" (Calm Obsidian) is the default. "nordic" (Nordic Forest) was retired:
# anyone who had it saved is moved to the default (see LEGACY_THEMES).
THEMES = ("obsidian", "modern", "glass", "midnight")
DEFAULT_THEME = "obsidian"
LEGACY_THEMES = {"nordic": DEFAULT_THEME}

# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

# Settings stored in dedicated users columns.
CORE_FIELDS = {
    "display_name": {"type": "text", "maxlen": 100, "default": ""},
    "email": {"type": "email"},
    "timezone": {"type": "timezone", "default": "UTC"},
    "default_focus_mins": {"type": "int", "min": 1, "max": 240, "default": 25},
    "break_mins": {"type": "int", "min": 1, "max": 60, "default": 5},
    "ai_tone": {
        "type": "choice",
        "choices": ("supportive", "balanced", "strict"),
        "default": "balanced",
    },
}

# Settings stored in users.preferences (JSONB).
PREFERENCES = {
    # Appearance & regional
    "theme": {"type": "choice", "choices": THEMES, "default": DEFAULT_THEME},
    "interface_size": {
        "type": "choice", "choices": ("small", "default", "large"), "default": "default",
    },
    "reduce_motion": {"type": "bool", "default": False},
    "time_format": {"type": "choice", "choices": ("12h", "24h"), "default": "12h"},
    "week_start": {"type": "choice", "choices": ("sunday", "monday"), "default": "sunday"},
    # Focus timer
    "long_break_mins": {"type": "int", "min": 5, "max": 90, "default": 15},
    "long_break_every": {"type": "int", "min": 2, "max": 10, "default": 4},
    "auto_start_breaks": {"type": "bool", "default": False},
    "auto_start_focus": {"type": "bool", "default": False},
    "daily_goal_mins": {"type": "int", "min": 10, "max": 720, "default": 120},
    "sound_enabled": {"type": "bool", "default": True},
    "sound_volume": {"type": "int", "min": 0, "max": 100, "default": 60},
    "notify_timer_end": {"type": "bool", "default": False},
    # Planner defaults
    "default_priority": {"type": "int", "min": 1, "max": 3, "default": 2},
    "default_task_minutes": {"type": "int", "min": 5, "max": 480, "default": 30},
    "default_due_time": {"type": "time", "default": "23:59"},
    "default_subject": {"type": "text", "maxlen": 40, "default": "General", "allow_empty": False},
    # AI assistant
    "ai_detail": {
        "type": "choice", "choices": ("concise", "balanced", "detailed"), "default": "balanced",
    },
    "ai_about": {"type": "text", "maxlen": 500, "multiline": True, "default": ""},
    "work_start": {"type": "time", "default": "08:00"},
    "work_end": {"type": "time", "default": "22:00"},
    # Dashboard
    "dashboard_show_ai_tip": {"type": "bool", "default": True},
    "dashboard_show_events": {"type": "bool", "default": True},
}

# Which keys each "Reset section to defaults" button restores.
SECTIONS = {
    "appearance": [
        "theme", "interface_size", "reduce_motion", "time_format", "week_start",
        "dashboard_show_ai_tip", "dashboard_show_events",
    ],
    "focus": [
        "default_focus_mins", "break_mins", "long_break_mins", "long_break_every",
        "auto_start_breaks", "auto_start_focus", "daily_goal_mins",
        "sound_enabled", "sound_volume", "notify_timer_end",
    ],
    "planner": ["default_priority", "default_task_minutes", "default_due_time", "default_subject"],
    "ai": ["ai_tone", "ai_detail", "ai_about", "work_start", "work_end"],
}

# Keys safe to expose to every page (no email, no free-text about-me).
PUBLIC_KEYS = (
    "display_name", "timezone", "default_focus_mins", "break_mins",
    "theme", "interface_size", "reduce_motion", "time_format", "week_start",
    "long_break_mins", "long_break_every", "auto_start_breaks", "auto_start_focus",
    "daily_goal_mins", "sound_enabled", "sound_volume", "notify_timer_end",
    "default_priority", "default_task_minutes", "default_due_time", "default_subject",
    "dashboard_show_ai_tip", "dashboard_show_events",
)


def _spec(key):
    return CORE_FIELDS.get(key) or PREFERENCES.get(key)


def defaults():
    """Default value for every non-account setting."""
    values = {key: spec["default"] for key, spec in PREFERENCES.items()}
    for key, spec in CORE_FIELDS.items():
        if "default" in spec:
            values[key] = spec["default"]
    return values


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

_TRUE = {"true", "1", "on", "yes"}
_FALSE = {"false", "0", "off", "no"}


def _coerce(key, value):
    """Return ``(clean_value, error)`` for one setting."""
    spec = _spec(key)
    kind = spec["type"]

    if kind == "bool":
        if isinstance(value, bool):
            return value, None
        if isinstance(value, int) and value in (0, 1):
            return bool(value), None
        text = str(value).strip().lower()
        if text in _TRUE:
            return True, None
        if text in _FALSE:
            return False, None
        return None, "Choose on or off."

    if kind == "int":
        if isinstance(value, bool):
            return None, "Enter a whole number."
        try:
            number = float(str(value).strip())
        except (TypeError, ValueError):
            return None, "Enter a whole number."
        if not number.is_integer():                 # nor are nan and inf
            return None, "Enter a whole number."
        number = int(number)
        if not spec["min"] <= number <= spec["max"]:
            return None, f"Enter a number from {spec['min']} to {spec['max']}."
        return number, None

    if kind == "choice":
        text = str(value).strip().lower()
        if text not in spec["choices"]:
            return None, "Pick one of the available options."
        return text, None

    if kind == "time":
        text = str(value).strip()
        if not TIME_RE.match(text):
            return None, "Enter a time like 09:30."
        return text, None

    if kind == "timezone":
        text = str(value).strip()
        if zone(text) is None:
            return None, "That timezone isn't recognised. Try a name like America/New_York."
        return text, None

    if kind == "email":
        text = str(value).strip().lower()
        if len(text) > 254 or not EMAIL_RE.match(text):
            return None, "Enter a valid email address."
        return text, None

    if kind == "text":
        text = CONTROL_CHARS_RE.sub("", str(value if value is not None else ""))
        if not spec.get("multiline"):
            text = " ".join(text.split())
        text = text.strip()
        if len(text) > spec["maxlen"]:
            return None, f"Keep this under {spec['maxlen']} characters."
        if not text and spec.get("allow_empty", True) is False:
            return None, "This can't be empty."
        return text, None

    return None, "Unsupported setting."


def _clean_stored_prefs(raw):
    """Merge stored JSON with defaults, discarding anything that no longer validates."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = {}
    if not isinstance(raw, dict):
        raw = {}

    if raw.get("theme") in LEGACY_THEMES:
        raw = {**raw, "theme": LEGACY_THEMES[raw["theme"]]}

    prefs = {}
    for key, spec in PREFERENCES.items():
        if key in raw:
            value, error = _coerce(key, raw[key])
            prefs[key] = spec["default"] if error else value
        else:
            prefs[key] = spec["default"]
    return prefs


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------

def _isoformat(value):
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat() + ("" if value.tzinfo else "Z")
    return str(value)


def get_settings(conn, user_id):
    """Return the complete settings dict for ``user_id`` (or None if missing)."""
    row = conn.execute(
        """SELECT username, email, display_name, default_focus_mins, break_mins,
                  ai_tone, timezone, preferences, created_at
             FROM users WHERE id = %s""",
        (user_id,),
    ).fetchone()
    if row is None:
        return None

    settings = _clean_stored_prefs(row["preferences"])
    settings.update({
        "username": row["username"],
        "email": row["email"] or "",
        "display_name": row["display_name"] or "",
        "timezone": row["timezone"] or "UTC",
        "default_focus_mins": row["default_focus_mins"] if row["default_focus_mins"] is not None else 25,
        "break_mins": row["break_mins"] if row["break_mins"] is not None else 5,
        "ai_tone": row["ai_tone"] or "balanced",
        "member_since": _isoformat(row["created_at"]),
    })
    return settings


def _public(settings):
    return {key: settings[key] for key in PUBLIC_KEYS if key in settings}


def request_prefs():
    """Public preferences for the current request (cached on ``flask.g``).

    Never raises: templates must still render if settings can't be loaded.
    """
    cached = g.get("_request_prefs")
    if cached is not None:
        return cached

    prefs = {key: value for key, value in defaults().items() if key in PUBLIC_KEYS}
    prefs["authenticated"] = False

    try:
        user_id = get_authenticated_user_id()
        if user_id is not None:
            settings = get_settings(db.get_db(), user_id)
            if settings:
                prefs = _public(settings)
                prefs["authenticated"] = True
    except Exception:
        current_app.logger.exception("Could not load user preferences for request")

    g._request_prefs = prefs
    return prefs


def get_task_defaults(user_id):
    """Planner defaults used when a task payload omits a field."""
    fallback = {
        "default_priority": PREFERENCES["default_priority"]["default"],
        "default_task_minutes": PREFERENCES["default_task_minutes"]["default"],
        "default_due_time": PREFERENCES["default_due_time"]["default"],
        "default_subject": PREFERENCES["default_subject"]["default"],
    }
    if user_id is None:
        return fallback
    try:
        row = db.get_db().execute(
            "SELECT preferences FROM users WHERE id = %s", (user_id,)
        ).fetchone()
    except Exception:
        current_app.logger.exception("Could not load planner defaults")
        return fallback
    if row is None:
        return fallback
    prefs = _clean_stored_prefs(row["preferences"])
    return {key: prefs[key] for key in fallback}


def get_ai_profile(conn, user_id):
    """AI-related settings used to build the assistant's instructions."""
    settings = get_settings(conn, user_id) or {}
    return {
        "tone": settings.get("ai_tone", "balanced"),
        "detail": settings.get("ai_detail", "balanced"),
        "about": settings.get("ai_about", ""),
        "work_start": settings.get("work_start", "08:00"),
        "work_end": settings.get("work_end", "22:00"),
    }


def apply_changes(conn, user_id, changes):
    """Validate and save ``changes``.

    Returns ``(settings, errors)``. Nothing is written unless every key is valid.
    """
    if not isinstance(changes, dict) or not changes:
        return None, {"_form": "No changes were provided."}

    current = get_settings(conn, user_id)
    if current is None:
        return None, {"_form": "Account not found."}
    new_email = False

    errors = {}
    core_updates = {}
    pref_updates = {}

    for key, raw in changes.items():
        if not isinstance(key, str) or _spec(key) is None:
            errors[str(key)] = "Unknown setting."
            continue
        value, error = _coerce(key, raw)
        if error:
            errors[key] = error
        elif key in CORE_FIELDS:
            core_updates[key] = value
        else:
            pref_updates[key] = value

    if "email" in core_updates:
        new_email = core_updates["email"] != current["email"].strip().lower()
        taken = conn.execute(
            "SELECT 1 FROM users WHERE lower(email) = %s AND id <> %s",
            (core_updates["email"], user_id),
        ).fetchone()
        if taken:
            errors["email"] = EMAIL_TAKEN

    merged = {**current, **core_updates, **pref_updates}
    if "work_start" not in errors and "work_end" not in errors:
        if merged["work_start"] >= merged["work_end"]:
            errors["work_end"] = "Finish time must be after the start time."

    if errors:
        return None, errors

    if core_updates:
        # Column names come from the CORE_FIELDS whitelist, never from the request.
        assignments = ", ".join(f"{column} = %s" for column in core_updates)
        if new_email:
            # Nobody has shown yet that they can read mail there. Without this, whoever puts a stranger's address
            # on their account gets the stranger's Google sign-in merged into it.
            db.ensure_auth_schema()
            assignments += ", email_verified = FALSE"
        values = [
            (core_updates[column] or None) if column == "display_name" else core_updates[column]
            for column in core_updates
        ]
        try:
            conn.execute(
                f"UPDATE users SET {assignments} WHERE id = %s",
                (*values, user_id),
            )
        except UniqueViolation:             # someone else took the address since we looked
            conn.rollback()
            return None, {"email": EMAIL_TAKEN}

    if pref_updates:
        conn.execute(
            """UPDATE users
                  SET preferences = COALESCE(preferences, '{}'::jsonb) || %s::jsonb
                WHERE id = %s""",
            (json.dumps(pref_updates), user_id),
        )

    conn.commit()
    if new_email and not email_service.verification_wait(user_id):
        email_service.send_welcome_and_verification_email(core_updates["email"])
    return get_settings(conn, user_id), {}


def password_is_secure(password):
    return (
        len(password) >= 12
        and any(c.isupper() for c in password)
        and any(c.islower() for c in password)
        and any(c.isdigit() for c in password)
        and any(not c.isalnum() for c in password)
    )


# ---------------------------------------------------------------------------
# Helpers for routes
# ---------------------------------------------------------------------------

def _error(message, code, status=400, **extra):
    return jsonify({"error": message, "code": code, **extra}), status


def _json_body():
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def has_password(conn, user_id):
    """False for accounts created through Google that never set a password.

    Fails safe (True) if the column can't be read, so nobody is ever offered a
    way to skip the password check because of a transient error.
    """
    try:
        db.ensure_auth_schema()
        row = conn.execute("SELECT password_set FROM users WHERE id = %s", (user_id,)).fetchone()
        return True if row is None else bool(row["password_set"])
    except Exception:  # noqa: BLE001
        conn.rollback()
        return True


def _user_password_hash(conn, user_id):
    row = conn.execute(
        "SELECT password_hash FROM users WHERE id = %s", (user_id,)
    ).fetchone()
    return row["password_hash"] if row else None


def _bump_session_version(conn, user_id):
    row = conn.execute(
        """UPDATE users SET session_version = COALESCE(session_version, 0) + 1
            WHERE id = %s RETURNING session_version""",
        (user_id,),
    ).fetchone()
    conn.commit()
    return row["session_version"] if row else 0


# ---------------------------------------------------------------------------
# Routes: read / write settings
# ---------------------------------------------------------------------------

@settings_bp.route("/api/settings", methods=["GET"])
@require_auth
def read_settings(user_id):
    settings = get_settings(db.get_db(), user_id)
    if settings is None:
        return _error("Account not found.", "NOT_FOUND", 404)
    return jsonify({"settings": settings, "defaults": defaults()})


@settings_bp.route("/api/settings", methods=["POST"])
@require_auth
def write_settings(user_id):
    changes = _json_body().get("changes")
    settings, errors = apply_changes(db.get_db(), user_id, changes)
    if errors:
        return _error(
            "Some settings need attention.", "VALIDATION_FAILED", 400, fields=errors
        )
    return jsonify({"success": True, "settings": settings})


@settings_bp.route("/api/settings/reset", methods=["POST"])
@require_auth
def reset_settings(user_id):
    section = str(_json_body().get("section", "")).strip().lower()
    if section not in SECTIONS:
        return _error("Unknown settings section.", "INVALID_SECTION", 400)

    base = defaults()
    changes = {key: base[key] for key in SECTIONS[section]}
    settings, errors = apply_changes(db.get_db(), user_id, changes)
    if errors:
        return _error("Could not reset this section.", "RESET_FAILED", 400, fields=errors)
    return jsonify({"success": True, "settings": settings})


# ---------------------------------------------------------------------------
# Routes: usage summary
# ---------------------------------------------------------------------------

@settings_bp.route("/api/settings/usage", methods=["GET"])
@require_auth
def usage_summary(user_id):
    conn = db.get_db()

    def scalar(sql, params=(user_id,)):
        row = conn.execute(sql, params).fetchone()
        return int(next(iter(row.values())) or 0) if row else 0

    tasks_open = scalar(
        "SELECT COUNT(*) FROM planner_tasks WHERE user_id = %s AND is_deleted = 0 AND completed = 0"
    )
    tasks_done = scalar(
        "SELECT COUNT(*) FROM planner_tasks WHERE user_id = %s AND is_deleted = 0 AND completed = 1"
    )
    sessions = scalar(
        "SELECT COUNT(*) FROM focus_sessions WHERE user_id = %s AND status = 'completed'"
    )
    minutes = scalar(
        """SELECT COALESCE(SUM(duration_minutes), 0)
             FROM focus_sessions WHERE user_id = %s AND status = 'completed'"""
    )
    events = scalar(
        "SELECT COUNT(*) FROM events WHERE user_id = %s AND is_deleted = 0"
    )
    badges = scalar("SELECT COUNT(*) FROM user_achievements WHERE user_id = %s")

    day_start = datetime.now(timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0, tzinfo=None
    )
    ai_today = scalar(
        "SELECT COUNT(*) FROM ai_request_log WHERE user_id = %s AND requested_at >= %s",
        (user_id, day_start),
    )

    ai_limit = None
    try:
        import ai  # imported lazily: ai.py depends on planner, which uses this module
        ai_limit = ai.MAX_DAILY_REQUESTS
    except Exception:
        current_app.logger.warning("Could not read the AI daily limit", exc_info=True)

    return jsonify({
        "tasks_open": tasks_open,
        "tasks_completed": tasks_done,
        "focus_sessions": sessions,
        "focus_minutes": minutes,
        "events": events,
        "achievements": badges,
        "ai_requests_today": ai_today,
        "ai_daily_limit": ai_limit,
    })


# ---------------------------------------------------------------------------
# Routes: security
# ---------------------------------------------------------------------------

def _wrong_password(user_id, stored_hash, password, field, message):
    """The answer when ``password`` isn't this account's, else None. Wrong ones are limited as on the login page:
    a browser left open must not be a way to find the password out."""
    wait = throttle.acquire(("password_check", user_id, *PASSWORD_FAILURES))
    if wait:
        return _error(throttle.retry_message(wait), "RATE_LIMITED", 429, retry_after=wait)
    if not stored_hash or not check_password_hash(stored_hash, password):
        return _error(message, "WRONG_PASSWORD", 403, fields={field: message})
    throttle.release("password_check", user_id)
    return None


@settings_bp.route("/api/settings/password", methods=["POST"])
@require_auth
def change_password(user_id):
    data = _json_body()
    current_password = str(data.get("current_password", ""))
    new_password = str(data.get("new_password", ""))
    confirm_password = str(data.get("confirm_password", ""))

    conn = db.get_db()
    if not has_password(conn, user_id):
        return _error(
            "Your account uses Google sign-in and has no password yet. Use “Forgot password” "
            "on the login page to set one.", "NO_PASSWORD_SET", 400)
    stored_hash = _user_password_hash(conn, user_id)
    refusal = _wrong_password(user_id, stored_hash, current_password, "current_password",
                              "Your current password is incorrect.")
    if refusal:
        return refusal

    if new_password != confirm_password:
        return _error("The new passwords don't match.", "PASSWORD_MISMATCH", 400,
                      fields={"confirm_password": "The new passwords don't match."})

    if not password_is_secure(new_password):
        return _error(
            "Use 12+ characters with upper and lower case letters, a number and a symbol.",
            "WEAK_PASSWORD", 400,
            fields={"new_password": "Use 12+ characters with upper and lower case letters, a number and a symbol."},
        )

    if check_password_hash(stored_hash, new_password):
        return _error("Choose a password you haven't used here.", "PASSWORD_REUSED", 400,
                      fields={"new_password": "Choose a password you haven't used here."})

    conn.execute(
        "UPDATE users SET password_hash = %s WHERE id = %s",
        (generate_password_hash(new_password), user_id),
    )
    # Sign every other device out; keep this one.
    session["sv"] = _bump_session_version(conn, user_id)
    return jsonify({"success": True, "message": "Password updated. Other devices were signed out."})


@settings_bp.route("/api/settings/sessions/revoke", methods=["POST"])
@require_auth
def revoke_other_sessions(user_id):
    session["sv"] = _bump_session_version(db.get_db(), user_id)
    return jsonify({"success": True, "message": "All other devices were signed out."})


# ---------------------------------------------------------------------------
# Routes: data tools
# ---------------------------------------------------------------------------

def _clear_completed_tasks(conn, user_id):
    return conn.execute(
        "DELETE FROM planner_tasks WHERE user_id = %s AND (completed = 1 OR is_deleted = 1)",
        (user_id,),
    ).rowcount


def _clear_focus_history(conn, user_id):
    return conn.execute(
        "DELETE FROM focus_sessions WHERE user_id = %s AND status <> 'active'",
        (user_id,),
    ).rowcount


def _clear_achievements(conn, user_id):
    return conn.execute(
        "DELETE FROM user_achievements WHERE user_id = %s", (user_id,)
    ).rowcount


DATA_TOOLS = {
    "completed-tasks": _clear_completed_tasks,
    "focus-history": _clear_focus_history,
    "achievements": _clear_achievements,
}


@settings_bp.route("/api/settings/data/<target>", methods=["POST"])
@require_auth
def clear_data(user_id, target):
    tool = DATA_TOOLS.get(target)
    if tool is None:
        return _error("Unknown data action.", "INVALID_TARGET", 404)
    if _json_body().get("confirm") is not True:
        return _error("Confirmation is required.", "CONFIRM_REQUIRED", 400)

    conn = db.get_db()
    removed = tool(conn, user_id)
    conn.commit()
    return jsonify({"success": True, "removed": removed})


@settings_bp.route("/api/settings/delete-account", methods=["POST"])
@require_auth
def delete_account(user_id):
    data = _json_body()
    if str(data.get("confirmation", "")).strip() != "DELETE":
        return _error("Type DELETE to confirm.", "CONFIRM_REQUIRED", 400,
                      fields={"confirmation": "Type DELETE to confirm."})

    conn = db.get_db()
    row = conn.execute(
        "SELECT password_hash, email FROM users WHERE id = %s", (user_id,)
    ).fetchone()
    # Google-created accounts have no password to check; typing DELETE still applies.
    if has_password(conn, user_id):
        refusal = _wrong_password(user_id, row and row["password_hash"], str(data.get("password", "")), "password",
                                  "Your password is incorrect.")
        if refusal:
            return refusal

    email = (row["email"] or "").strip().lower()

    # All user-owned tables reference users(id) ON DELETE CASCADE.
    if email:
        conn.execute("DELETE FROM newsletter_subscribers WHERE lower(email) = %s", (email,))
    conn.execute("DELETE FROM users WHERE id = %s", (user_id,))
    conn.commit()

    # Privacy Policy: erase the address from Resend Contacts too. Queued on a
    # background thread and never raises, so deletion can't hang on a third party.
    if email:
        email_service.remove_newsletter_contact(email)

    session.clear()
    return jsonify({"success": True, "redirect": "/"})


# ---------------------------------------------------------------------------
# Routes: export
# ---------------------------------------------------------------------------

def _csv_safe(value):
    """Neutralise spreadsheet formula injection in exported cells."""
    text = "" if value is None else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def _rows(conn, sql, params):
    return [dict(row) for row in conn.execute(sql, params).fetchall()]


def _collect_export(conn, user_id):
    settings = get_settings(conn, user_id) or {}
    return {
        "exported_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "note": "All timestamps are UTC. Task due dates/times are in your own timezone.",
        "profile": {
            key: settings.get(key)
            for key in ("username", "email", "display_name", "timezone", "member_since")
        },
        "settings": {key: value for key, value in settings.items()
                     if key in PREFERENCES or key in ("default_focus_mins", "break_mins", "ai_tone")},
        "tasks": _rows(
            conn,
            """SELECT id, parent_id, title, subject, priority, due_date, due_time,
                      estimated_minutes, completed, completed_at, notes, created_at
                 FROM planner_tasks WHERE user_id = %s AND is_deleted = 0 ORDER BY id""",
            (user_id,),
        ),
        "focus_sessions": _rows(
            conn,
            """SELECT fs.id, fs.mode, fs.status, fs.started_at, fs.completed_at,
                      fs.duration_minutes, fs.note, pt.title AS task_title
                 FROM focus_sessions fs
                 LEFT JOIN planner_tasks pt ON pt.id = fs.task_id AND pt.user_id = fs.user_id
                WHERE fs.user_id = %s ORDER BY fs.id""",
            (user_id,),
        ),
        "events": _rows(
            conn,
            """SELECT id, title, description, location, category, start_time, end_time,
                      is_all_day, source
                 FROM events WHERE user_id = %s AND is_deleted = 0 ORDER BY id""",
            (user_id,),
        ),
        "achievements": _rows(
            conn,
            """SELECT a.title, a.description, ua.earned_at
                 FROM user_achievements ua JOIN achievements a ON a.id = ua.achievement_id
                WHERE ua.user_id = %s ORDER BY ua.earned_at""",
            (user_id,),
        ),
    }


def _csv_section(writer, title, columns, rows):
    writer.writerow([title])
    writer.writerow(columns)
    for row in rows:
        writer.writerow([_csv_safe(row.get(column)) for column in columns])
    writer.writerow([])


@settings_bp.route("/settings/export", methods=["GET"])
@require_auth
def export_data(user_id):
    export = _collect_export(db.get_db(), user_id)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d")

    if request.args.get("format", "csv").lower() == "json":
        return Response(
            json.dumps(export, indent=2, default=str),
            mimetype="application/json",
            headers={"Content-Disposition": f"attachment; filename=syllabix-export-{stamp}.json"},
        )

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    _csv_section(writer, "TASKS",
                 ["id", "parent_id", "title", "subject", "priority", "due_date", "due_time",
                  "estimated_minutes", "completed", "completed_at", "notes", "created_at"],
                 export["tasks"])
    _csv_section(writer, "FOCUS SESSIONS (UTC)",
                 ["id", "mode", "status", "started_at", "completed_at",
                  "duration_minutes", "task_title", "note"],
                 export["focus_sessions"])
    _csv_section(writer, "CALENDAR EVENTS (UTC)",
                 ["id", "title", "description", "location", "category",
                  "start_time", "end_time", "is_all_day", "source"],
                 export["events"])
    _csv_section(writer, "ACHIEVEMENTS", ["title", "description", "earned_at"],
                 export["achievements"])

    return Response(
        buffer.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename=syllabix-export-{stamp}.csv"},
    )





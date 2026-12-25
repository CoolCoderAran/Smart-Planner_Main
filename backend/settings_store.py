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

import achievements
import db
import email_service
import password_reset
import throttle
from api import api_error, json_body
from auth import get_authenticated_user_id, is_guest, require_auth
from timezones import user_zone, utc_iso, zone
from validator import email_is_plausible

settings_bp = Blueprint("settings_api", __name__)

TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
EMAIL_TAKEN = "That email is already used by another account."
NO_EMAIL_IN_DEMO = "The demo has no email address. Create a free account to use yours."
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
        if not email_is_plausible(text):
            return None, "Enter a valid email address."
        return text, None

    text = CONTROL_CHARS_RE.sub("", str(value if value is not None else ""))        # kind == "text"
    if not spec.get("multiline"):
        text = " ".join(text.split())
    text = text.strip()
    if len(text) > spec["maxlen"]:
        return None, f"Keep this under {spec['maxlen']} characters."
    if not text and spec.get("allow_empty", True) is False:
        return None, "This can't be empty."
    return text, None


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
        "member_since": utc_iso(row["created_at"]),
    })
    return settings


def _public(settings):
    return {key: settings[key] for key in PUBLIC_KEYS if key in settings}


def uses_24h(conn, user_id):
    return get_settings(conn, user_id)["time_format"] == "24h"


def request_prefs():
    """Public preferences for the current request (cached on ``flask.g``).

    Never raises: templates must still render if settings can't be loaded.
    """
    cached = g.get("_request_prefs")
    if cached is not None:
        return cached

    prefs = {key: value for key, value in defaults().items() if key in PUBLIC_KEYS}
    prefs["authenticated"] = prefs["demo"] = False

    try:
        user_id = get_authenticated_user_id()
        if user_id is not None:
            settings = get_settings(db.get_db(), user_id)
            if settings:
                prefs = _public(settings)
                prefs["authenticated"], prefs["demo"] = True, is_guest()
    except Exception as exc:  # noqa: BLE001
        if not db.unreachable(exc):             # that is in the log already, once for every request
            current_app.logger.exception("Could not load user preferences for request")

    g._request_prefs = prefs
    return prefs


def get_task_defaults(user_id):
    """Planner defaults used when a task payload omits a field."""
    row = db.get_db().execute("SELECT preferences FROM users WHERE id = %s", (user_id,)).fetchone()
    prefs = _clean_stored_prefs(row["preferences"])
    return {key: prefs[key] for key in SECTIONS["planner"]}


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
    new_email = False                   # (its owner has shown the password: see _proof_for_address)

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

    if "email" in core_updates and is_guest():      # it would send mail to any address a visitor types
        errors["email"] = NO_EMAIL_IN_DEMO
    elif "email" in core_updates:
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
        if new_email:
            password_reset.withdraw(conn, user_id)      # those links went to the old address

    if pref_updates:
        conn.execute(
            """UPDATE users
                  SET preferences = COALESCE(preferences, '{}'::jsonb) || %s::jsonb
                WHERE id = %s""",
            (json.dumps(pref_updates), user_id),
        )

    conn.commit()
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


def has_password(conn, user_id):
    """False for accounts created through Google that never set a password."""
    return conn.execute("SELECT password_set FROM users WHERE id = %s", (user_id,)).fetchone()["password_set"]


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
        return api_error("Account not found.", "NOT_FOUND", 404)
    return jsonify({"settings": settings, "defaults": defaults()})


def _proof_for_address(user_id, account, changes, password):
    """Whoever has the address can have the account: that is where “Forgot password” sends the way in. So a new one needs the
    password, as a new password and deleting the account do. The answer if that is missing, else None."""
    if not isinstance(changes, dict) or "email" not in changes or is_guest():           # (a guest has none, apply_changes says so)
        return None
    wanted, error = _coerce("email", changes["email"])
    if error or wanted == (account["email"] or "").strip().lower():
        return None
    if not account["password_set"]:
        message = "Your account has no password yet. Set one first, with “Forgot password” on the login page."
        return api_error(message, "NO_PASSWORD_SET", 400, fields={"email": message})
    if not password:
        message = "Enter your password to change your email address."
        return api_error(message, "PASSWORD_REQUIRED", 403, fields={"email_password": message})
    return _wrong_password(user_id, account["password_hash"], str(password), "email_password", "That’s not your password.")


@settings_bp.route("/api/settings", methods=["POST"])
@require_auth
def write_settings(user_id):
    conn, data = db.get_db(), json_body()
    account = conn.execute("SELECT email, email_verified, password_hash, password_set FROM users WHERE id = %s", (user_id,)).fetchone()
    changes = data.get("changes")
    refusal = _proof_for_address(user_id, account, changes, data.get("password"))
    if refusal:
        return refusal
    settings, errors = apply_changes(conn, user_id, changes)
    if errors:
        return api_error(
            "Some settings need attention.", "VALIDATION_FAILED", 400, fields=errors
        )
    answer = {"success": True, "settings": settings}
    if settings["email"] != (account["email"] or ""):
        # The old address is told, with a way back. Only one that had been confirmed: any other may be a stranger's, mistyped.
        if account["email"] and account["email_verified"]:
            email_service.send_address_changed_email(user_id, account["email"], settings["email"])
        answer["confirmation_sent"] = not email_service.verification_wait(user_id) and email_service.send_verification_email(settings["email"])
    return jsonify(answer)


@settings_bp.route("/api/settings/reset", methods=["POST"])
@require_auth
def reset_settings(user_id):
    section = str(json_body().get("section", "")).strip().lower()
    if section not in SECTIONS:
        return api_error("Unknown settings section.", "INVALID_SECTION", 400)

    base = defaults()
    changes = {key: base[key] for key in SECTIONS[section]}
    settings, _errors = apply_changes(db.get_db(), user_id, changes)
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
    badges = scalar("SELECT COUNT(*) FROM user_achievements WHERE user_id = %s AND left(achievement_id, 8) = 'mastery_'")    # those on Analytics

    import ai  # imported lazily: ai.py depends on planner, which uses this module
    ai_today = scalar(
        "SELECT COUNT(*) FROM ai_request_log WHERE user_id = %s AND requested_at >= %s",
        (user_id, ai.day_start(conn, user_id)),
    )
    return jsonify({
        "tasks_open": tasks_open,
        "tasks_completed": tasks_done,
        "focus_sessions": sessions,
        "focus_minutes": minutes,
        "events": events,
        "achievements": badges,
        "ai_requests_today": ai_today,
        "ai_daily_limit": ai.daily_limit(),
    })


# ---------------------------------------------------------------------------
# Routes: security
# ---------------------------------------------------------------------------

def _wrong_password(user_id, stored_hash, password, field, message):
    """The answer when ``password`` isn't this account's, else None. Wrong ones are limited as on the login page:
    a browser left open must not be a way to find the password out."""
    wait = throttle.acquire(("password_check", user_id, *PASSWORD_FAILURES))
    if wait:
        return throttle.refusal(wait)
    if not stored_hash or not check_password_hash(stored_hash, password):
        return api_error(message, "WRONG_PASSWORD", 403, fields={field: message})
    throttle.release("password_check", user_id)
    return None


@settings_bp.route("/api/settings/password", methods=["POST"])
@require_auth
def change_password(user_id):
    data = json_body()
    current_password = str(data.get("current_password", ""))
    new_password = str(data.get("new_password", ""))
    confirm_password = str(data.get("confirm_password", ""))

    conn = db.get_db()
    if not has_password(conn, user_id):
        return api_error("Your account has no password yet. Set one with “Forgot password” on the login page.", "NO_PASSWORD_SET", 400)
    stored_hash = _user_password_hash(conn, user_id)
    refusal = _wrong_password(user_id, stored_hash, current_password, "current_password",
                              "Your current password is incorrect.")
    if refusal:
        return refusal

    if new_password != confirm_password:
        return api_error("The new passwords don't match.", "PASSWORD_MISMATCH", 400,
                         fields={"confirm_password": "The new passwords don't match."})

    if not password_is_secure(new_password):
        rule = "Use 12+ characters with upper and lower case letters, a number and a symbol."
        return api_error(rule, "WEAK_PASSWORD", 400, fields={"new_password": rule})

    if check_password_hash(stored_hash, new_password):
        return api_error("Choose a password you haven't used here.", "PASSWORD_REUSED", 400,
                         fields={"new_password": "Choose a password you haven't used here."})

    conn.execute(
        "UPDATE users SET password_hash = %s WHERE id = %s",
        (generate_password_hash(new_password), user_id),
    )
    password_reset.withdraw(conn, user_id)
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
        "DELETE FROM planner_tasks WHERE user_id = %s AND archived_at IS NULL AND (completed = 1 OR is_deleted = 1)",
        (user_id,),
    ).rowcount


def _clear_focus_history(conn, user_id):
    return conn.execute(
        "DELETE FROM focus_sessions WHERE user_id = %s AND status <> 'active'",
        (user_id,),
    ).rowcount


def _clear_chat_history(conn, user_id):
    return conn.execute(            # their messages go with them
        "DELETE FROM chat_threads WHERE user_id = %s", (user_id,)
    ).rowcount


DATA_TOOLS = {
    "completed-tasks": _clear_completed_tasks,
    "focus-history": _clear_focus_history,
    "achievements": achievements.reset,
    "chat-history": _clear_chat_history,
}


@settings_bp.route("/api/settings/data/<target>", methods=["POST"])
@require_auth
def clear_data(user_id, target):
    tool = DATA_TOOLS.get(target)
    if tool is None:
        return api_error("Unknown data action.", "INVALID_TARGET", 404)
    if json_body().get("confirm") is not True:
        return api_error("Confirmation is required.", "CONFIRM_REQUIRED", 400)

    conn = db.get_db()
    removed = tool(conn, user_id)
    conn.commit()
    return jsonify({"success": True, "removed": removed})


@settings_bp.route("/api/settings/delete-account", methods=["POST"])
@require_auth
def delete_account(user_id):
    data = json_body()
    if str(data.get("confirmation", "")).strip() != "DELETE":
        return api_error("Type DELETE to confirm.", "CONFIRM_REQUIRED", 400,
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
    text = "" if value is None else ", ".join(map(str, value)) if isinstance(value, list) else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def _rows(conn, sql, params):
    return [dict(row) for row in conn.execute(sql, params).fetchall()]


def _collect_export(conn, user_id):
    settings = get_settings(conn, user_id) or {}
    return {
        "exported_at": utc_iso(datetime.now(timezone.utc)),
        "note": "All timestamps are UTC. Task due dates/times are in your own timezone.",
        "profile": {
            key: settings.get(key)
            for key in ("username", "email", "display_name", "timezone", "member_since")
        },
        "settings": {key: value for key, value in settings.items()
                     if key in PREFERENCES or key in ("default_focus_mins", "break_mins", "ai_tone")},
        "notepad": conn.execute("SELECT focus_notes FROM users WHERE id = %s", (user_id,)).fetchone()["focus_notes"] or "",
        "tasks": _rows(
            conn,
            """SELECT t.id, t.parent_id, t.title, t.subject, t.priority, t.due_date, t.due_time, t.recurrence,
                      t.estimated_minutes, t.completed, t.completed_at, t.archived_at, t.notes, t.created_at,
                      ARRAY(SELECT d.depends_on_task_id FROM task_dependencies d WHERE d.task_id = t.id ORDER BY 1) AS waits_for
                 FROM planner_tasks t WHERE t.user_id = %s AND (t.is_deleted = 0 OR t.archived_at IS NOT NULL) ORDER BY t.id""",
            (user_id,),
        ),
        "rules": _rows(
            conn,
            """SELECT name, kind, source_nl AS written_as, lisp_code AS code, is_active, created_at
                 FROM symbolic_rules WHERE user_id = %s ORDER BY id""",
            (user_id,),
        ),
        "chats": _rows(
            conn,
            """SELECT t.id AS conversation, t.title, m.created_at, m.role AS said_by, m.content AS text
                 FROM chat_messages m JOIN chat_threads t ON t.id = m.thread_id
                WHERE m.user_id = %s ORDER BY t.id, m.id""",
            (user_id,),
        ),
        "reviews": _rows(
            conn,
            """SELECT t.title AS task_title, s.reps AS reviews_done, s.last_reviewed_at, s.next_review_at
                 FROM fsrs_states s JOIN planner_tasks t ON t.id = s.task_id WHERE s.user_id = %s AND t.is_deleted = 0 ORDER BY s.id""",
            (user_id,),
        ),
        "focus_sessions": _rows(
            conn,
            """SELECT fs.id, fs.mode, fs.status, fs.started_at, fs.completed_at,
                      fs.duration_minutes, fs.outcome, fs.note, pt.title AS task_title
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
        "feedback": _rows(
            conn, "SELECT created_at, kind, message, route FROM user_feedback WHERE user_id = %s ORDER BY id", (user_id,)),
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
    conn = db.get_db()
    export = _collect_export(conn, user_id)
    stamp = datetime.now(user_zone(conn, user_id)).strftime("%Y%m%d")

    if request.args.get("format", "csv").lower() == "json":
        return Response(
            json.dumps(export, indent=2, default=str),
            mimetype="application/json",
            headers={"Content-Disposition": f"attachment; filename=syllabix-export-{stamp}.json"},
        )

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    _csv_section(writer, "TASKS",
                 ["id", "parent_id", "title", "subject", "priority", "due_date", "due_time", "recurrence",
                  "estimated_minutes", "completed", "completed_at", "archived_at", "waits_for", "notes", "created_at"],
                 export["tasks"])
    _csv_section(writer, "FOCUS SESSIONS (UTC)",
                 ["id", "mode", "status", "started_at", "completed_at",
                  "duration_minutes", "outcome", "task_title", "note"],
                 export["focus_sessions"])
    _csv_section(writer, "CALENDAR EVENTS (UTC)",
                 ["id", "title", "description", "location", "category",
                  "start_time", "end_time", "is_all_day", "source"],
                 export["events"])
    _csv_section(writer, "MEMORY REVIEWS (UTC)", ["task_title", "reviews_done", "last_reviewed_at", "next_review_at"], export["reviews"])
    _csv_section(writer, "SCHEDULING RULES", ["name", "kind", "written_as", "code", "is_active", "created_at"], export["rules"])
    _csv_section(writer, "SYLLABIX AI CHATS (UTC)", ["conversation", "title", "created_at", "said_by", "text"], export["chats"])
    _csv_section(writer, "NOTEPAD", ["text"], [{"text": export["notepad"]}] if export["notepad"] else [])
    _csv_section(writer, "ACHIEVEMENTS", ["title", "description", "earned_at"],
                 export["achievements"])
    _csv_section(writer, "FEEDBACK (UTC)", ["created_at", "kind", "message", "route"], export["feedback"])

    return Response(
        buffer.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename=syllabix-export-{stamp}.csv"},
    )





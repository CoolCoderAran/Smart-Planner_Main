from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from flask import (
    Blueprint,
    current_app,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from psycopg.errors import UniqueViolation

import achievements
import db
import streaks
from auth import get_authenticated_user_id

focus_bp = Blueprint("focus", __name__)

ALLOWED_FOCUS_MODES = {
    "pomodoro",
    "deepwork",
    "quickburst",
    "examcrunch",
    "custom",
    "countdown",     # Execution Cockpit: one block of the task's calibrated length
    "flowtime",      # Execution Cockpit: open-ended stopwatch (no planned length)
}

# Hard ceiling for a single session when no planned length was recorded.
MAX_SESSION_MINUTES = 720
# Sessions left "active" for longer than this are treated as abandoned.
STALE_SESSION_HOURS = 12


def _json_error(message, code, status):
    return jsonify({"error": message, "code": code}), status


def _auth_redirect():
    """Match app.py's behavior for unauthenticated page and API requests."""
    if request.method in {"POST", "PUT", "PATCH", "DELETE"} and (
        request.path.startswith("/api/")
        or request.is_json
        or request.headers.get("X-Requested-With") == "XMLHttpRequest"
    ):
        return _json_error("Unauthorized access.", "AUTH_REQUIRED", 401)

    return redirect(url_for("login"))


def _utc_now():
    return datetime.now(timezone.utc)


def _parse_utc_timestamp(value):
    if not value:
        return None

    try:
        clean_value = (
            str(value).replace(" ", "T").replace("Z", "+00:00")
        )
        parsed = datetime.fromisoformat(clean_value)
    except (ValueError, TypeError):
        return None

    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)

    return parsed.astimezone(timezone.utc)


def _iso_utc(value):
    """Format a stored UTC timestamp (datetime or string) as ISO-8601 with Z."""
    parsed = _parse_utc_timestamp(value)
    return parsed.strftime("%Y-%m-%dT%H:%M:%SZ") if parsed else None


def _user_row(user_id):
    return db.get_db().execute(
        """SELECT id, username, password_hash, display_name,
                  default_focus_mins, break_mins, ai_tone, timezone
             FROM users
            WHERE id = %s""",
        (user_id,),
    ).fetchone()


def _get_user_timezone(user_id=None):
    if user_id:
        user = _user_row(user_id)
        if user and user["timezone"]:
            try:
                return ZoneInfo(user["timezone"])
            except (ZoneInfoNotFoundError, ValueError):
                pass

    header_tz = request.headers.get("X-Timezone")
    if header_tz:
        try:
            return ZoneInfo(header_tz)
        except (ZoneInfoNotFoundError, ValueError):
            pass

    return timezone.utc


def _user_day_utc_bounds(user_id=None, target_date=None):
    """Return UTC boundaries for a user's local calendar day."""
    tz = _get_user_timezone(user_id)

    if target_date is None:
        local_date = datetime.now(tz).date()
    elif isinstance(target_date, str):
        local_date = datetime.strptime(
            target_date, "%Y-%m-%d"
        ).date()
    else:
        local_date = target_date

    start_local = datetime.combine(
        local_date,
        datetime.min.time(),
        tzinfo=tz,
    )
    end_local = start_local + timedelta(days=1)

    start_utc = start_local.astimezone(timezone.utc).strftime(
        "%Y-%m-%d %H:%M:%S"
    )
    end_utc = end_local.astimezone(timezone.utc).strftime(
        "%Y-%m-%d %H:%M:%S"
    )

    return start_utc, end_utc


@focus_bp.route("/study")
@focus_bp.route("/focus")
def study():
    user_id = get_authenticated_user_id()
    if user_id is None:
        return _auth_redirect()

    user = _user_row(user_id)
    if user is None:
        session.clear()
        return _auth_redirect()

    rows = db.get_db().execute(
        """SELECT id, title, subject
             FROM planner_tasks
            WHERE user_id = %s
              AND is_deleted = 0
              AND completed = 0
            ORDER BY COALESCE(due_date, '9999-12-31') ASC,
                     priority ASC,
                     id ASC""",
        (user_id,),
    ).fetchall()

    return render_template(
        "study.html",
        planner_tasks=[dict(row) for row in rows],
        selected_task_id=request.args.get("task_id", type=int),
        default_focus_mins=(
            user["default_focus_mins"]
            if user["default_focus_mins"] is not None
            else 25
        ),
        break_mins=(
            user["break_mins"]
            if user["break_mins"] is not None
            else 5
        ),
    )


@focus_bp.route("/focus/active", methods=["GET"])
def get_active_focus_session():
    user_id = get_authenticated_user_id()
    if user_id is None:
        return _json_error("Unauthorized access.", "AUTH_REQUIRED", 401)

    conn = db.get_db()
    row = conn.execute(
        """SELECT id, started_at, paused_at, total_paused_seconds,
                  mode, task_id, planned_minutes, pause_count, extended_minutes,
                  est_minutes, calibrated_minutes
             FROM focus_sessions
            WHERE user_id = %s AND status = 'active'
            ORDER BY id DESC
            LIMIT 1""",
        (user_id,),
    ).fetchone()

    if not row:
        return jsonify({"active": None})

    return jsonify({
        "active": {
            "id": row["id"],
            "started_at": _iso_utc(row["started_at"]),
            "paused_at": _iso_utc(row["paused_at"]),
            "total_paused_seconds": row["total_paused_seconds"] or 0,
            "mode": row["mode"] or "pomodoro",
            "task_id": row["task_id"],
            "planned_minutes": row["planned_minutes"],
            "pause_count": row["pause_count"] or 0,
            "extended_minutes": row["extended_minutes"] or 0,
            "est_minutes": row["est_minutes"],
            "calibrated_minutes": row["calibrated_minutes"],
        }
    })


@focus_bp.route("/focus/start", methods=["POST"])
def start_focus():
    user_id = get_authenticated_user_id()
    if user_id is None:
        return _json_error("Unauthorized access.", "AUTH_REQUIRED", 401)

    data = (
        request.get_json(silent=True)
        if request.is_json
        else request.form
    ) or {}

    mode = str(data.get("mode", "pomodoro")).strip().lower()[:30]
    mode = mode or "pomodoro"
    if mode not in ALLOWED_FOCUS_MODES:
        mode = "pomodoro"

    planned_minutes = data.get("planned_minutes")
    try:
        planned_minutes = (
            int(planned_minutes) if planned_minutes not in (None, "") else None
        )
    except (TypeError, ValueError):
        planned_minutes = None
    if planned_minutes is not None and not 1 <= planned_minutes <= 600:
        planned_minutes = None
    if mode == "flowtime":
        planned_minutes = None

    task_id = data.get("task_id")
    if task_id in (None, "", "0", 0):
        task_id = None
    else:
        try:
            task_id = int(task_id)
        except (TypeError, ValueError):
            return _json_error("Invalid task ID.", "INVALID_TASK_ID", 400)

        owned_task = db.get_db().execute(
            """SELECT id
                 FROM planner_tasks
                WHERE id = %s
                  AND user_id = %s
                  AND is_deleted = 0
                  AND completed = 0""",
            (task_id, user_id),
        ).fetchone()

        if not owned_task:
            return _json_error(
                "Task not found or permission denied.",
                "TASK_NOT_FOUND",
                404,
            )

    conn = db.get_db()
    now = _utc_now()
    snapshot = _session_snapshot(conn, user_id, task_id, now)

    # Sessions forgotten in a closed tab must not block new ones forever.
    conn.execute(
        """UPDATE focus_sessions
              SET status = 'abandoned',
                  completed_at = %s,
                  paused_at = NULL
            WHERE user_id = %s
              AND status = 'active'
              AND started_at < %s""",
        (
            now.strftime("%Y-%m-%d %H:%M:%S"),
            user_id,
            (now - timedelta(hours=STALE_SESSION_HOURS)).strftime("%Y-%m-%d %H:%M:%S"),
        ),
    )

    active = conn.execute(
        """SELECT id
             FROM focus_sessions
            WHERE user_id = %s AND status = 'active'
            LIMIT 1""",
        (user_id,),
    ).fetchone()

    if active:
        conn.commit()
        return _json_error(
            "A Focus session is already active.",
            "FOCUS_ALREADY_ACTIVE",
            409,
        )

    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        cursor = conn.execute(
            """INSERT INTO focus_sessions
                   (user_id, task_id, started_at, completed_at,
                    duration_minutes, status, mode, planned_minutes,
                    est_minutes, calibrated_minutes, time_bucket, last_heartbeat_at)
               VALUES (%s, %s, %s, NULL, 0, 'active', %s, %s, %s, %s, %s, %s)
               RETURNING id""",
            (user_id, task_id, now_iso, mode, planned_minutes,
             snapshot["est_minutes"], snapshot["calibrated_minutes"], snapshot["time_bucket"],
             now.strftime("%Y-%m-%d %H:%M:%S")),
        )
        conn.commit()
    except UniqueViolation:
        # Two tabs started a session at the same moment.
        conn.rollback()
        return _json_error(
            "A Focus session is already active.",
            "FOCUS_ALREADY_ACTIVE",
            409,
        )

    return jsonify({
        "success": True,
        "session_id": cursor.fetchone()["id"],
        "started_at": now_iso,
        "planned_minutes": planned_minutes,
        "mode": mode,
        **snapshot,
    })


def _session_snapshot(conn, user_id, task_id, now):
    """Telemetry recorded at start: the task's estimate, its velocity-calibrated length, and the
    student's local time-of-day bucket (morning / afternoon / evening / night)."""
    import telemetry_engine
    out = {"est_minutes": None, "calibrated_minutes": None, "time_bucket": None}
    try:
        import scheduling_data
        tz = scheduling_data.user_tz(conn, user_id)
        out["time_bucket"] = telemetry_engine.time_of_day_bucket(now.astimezone(tz).hour)
        if task_id:
            task = conn.execute(
                "SELECT estimated_minutes, subject, calibration_opt_out FROM planner_tasks WHERE id = %s AND user_id = %s",
                (task_id, user_id),
            ).fetchone()
            if task and task["estimated_minutes"]:
                out["est_minutes"] = int(task["estimated_minutes"])
                if task["calibration_opt_out"]:
                    out["calibrated_minutes"] = out["est_minutes"]
                else:
                    profile = telemetry_engine.get_profile(conn, user_id, tz=tz)
                    out["calibrated_minutes"] = telemetry_engine.calibrate(
                        profile, task["estimated_minutes"], task["subject"])["minutes"]
        conn.commit()
    except Exception:  # noqa: BLE001 - the snapshot is optional; never block a session on it
        conn.rollback()
        current_app.logger.exception("Focus telemetry snapshot failed; user_id=%s", user_id)
    return out


def _refresh_profile(conn, user_id):
    """Recompute the velocity / energy profile after a session ends (the focus data's
    fingerprint changed, so get_profile rebuilds and persists it)."""
    try:
        import scheduling_data
        import telemetry_engine
        telemetry_engine.get_profile(conn, user_id, tz=scheduling_data.user_tz(conn, user_id))
        conn.commit()
    except Exception:  # noqa: BLE001
        conn.rollback()
        current_app.logger.exception("Velocity profile refresh failed; user_id=%s", user_id)


@focus_bp.route("/focus/pause", methods=["POST"])
def pause_focus():
    user_id = get_authenticated_user_id()
    if user_id is None:
        return _json_error("Unauthorized access.", "AUTH_REQUIRED", 401)

    data = (
        request.get_json(silent=True)
        if request.is_json
        else request.form
    ) or {}

    try:
        session_id = int(data.get("session_id"))
    except (TypeError, ValueError):
        return _json_error(
            "A valid focus session ID is required.",
            "INVALID_SESSION_ID",
            400,
        )

    conn = db.get_db()
    now_iso = _utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")

    changed = conn.execute(
        """UPDATE focus_sessions
              SET paused_at = %s,
                  pause_count = pause_count + 1
            WHERE id = %s
              AND user_id = %s
              AND status = 'active'
              AND paused_at IS NULL""",
        (now_iso, session_id, user_id),
    ).rowcount
    conn.commit()

    if not changed:
        return _json_error(
            "Focus session is not active or is already paused.",
            "SESSION_NOT_PAUSABLE",
            409,
        )

    return jsonify({
        "success": True,
        "session_id": session_id,
        "paused_at": now_iso,
    })


@focus_bp.route("/focus/complete", methods=["POST"])
def complete_focus():
    user_id = get_authenticated_user_id()
    if user_id is None:
        return _json_error("Unauthorized access.", "AUTH_REQUIRED", 401)

    data = (
        request.get_json(silent=True)
        if request.is_json
        else request.form
    ) or {}

    note = str(data.get("note", "")).strip()
    if len(note) > 10_000:
        return _json_error(
            "Note exceeds maximum length of 10 000 characters.",
            "NOTE_TOO_LONG",
            400,
        )

    try:
        session_id = int(data.get("session_id"))
    except (TypeError, ValueError):
        return _json_error(
            "A valid focus session ID is required.",
            "INVALID_SESSION_ID",
            400,
        )

    conn = db.get_db()
    row = conn.execute(
        """SELECT id, task_id, started_at, status, paused_at, mode,
                  total_paused_seconds, duration_minutes, planned_minutes, calibrated_minutes
             FROM focus_sessions
            WHERE id = %s AND user_id = %s""",
        (session_id, user_id),
    ).fetchone()

    if not row:
        return _json_error(
            "Focus session not found.",
            "SESSION_NOT_FOUND",
            404,
        )

    if row["status"] == "completed":
        return jsonify({
            "success": True,
            "already": "completed",
            "session_id": session_id,
            "minutes": row["duration_minutes"],
            "message": "This Focus session was already completed.",
        }), 200

    if row["status"] == "abandoned":
        return jsonify({
            "success": False,
            "already": "abandoned",
            "session_id": session_id,
            "message": (
                "This Focus session was already abandoned "
                "and can't be completed."
            ),
        }), 409

    started = _parse_utc_timestamp(row["started_at"])
    if started is None:
        return _json_error(
            "Stored focus start time is invalid.",
            "SESSION_TIME_INVALID",
            500,
        )

    now = _utc_now()
    if now < started:
        return _json_error(
            "Session completion time is before start time.",
            "SESSION_TIME_INVALID",
            400,
        )

    total_paused_seconds = row["total_paused_seconds"] or 0
    if row["paused_at"]:
        paused_since = _parse_utc_timestamp(row["paused_at"])
        if paused_since:
            total_paused_seconds += max(
                0,
                (now - paused_since).total_seconds(),
            )

    elapsed_seconds = max(
        0,
        (now - started).total_seconds() - total_paused_seconds,
    )
    # A completion replayed after a network outage carries the tab's own active time; it can
    # only lower the credit (the server clock stays the ceiling).
    client_seconds = data.get("client_active_seconds")
    try:
        client_seconds = int(client_seconds) if client_seconds not in (None, "") else None
    except (TypeError, ValueError):
        client_seconds = None
    if client_seconds is not None and 0 <= client_seconds < elapsed_seconds:
        elapsed_seconds = client_seconds
    # Never credit more than the planned length (or the hard ceiling), so a
    # session left open overnight cannot log hours of fake focus time.
    if row["mode"] == "flowtime" and not row["planned_minutes"]:
        import telemetry_engine
        elapsed_minutes = telemetry_engine.credited_minutes(
            elapsed_seconds / 60, None, row["calibrated_minutes"])
    else:
        max_minutes = row["planned_minutes"] or MAX_SESSION_MINUTES
        elapsed_minutes = min(max(1, round(elapsed_seconds / 60)), max_minutes)
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")

    updated = conn.execute(
        """UPDATE focus_sessions
              SET completed_at = %s,
                  duration_minutes = %s,
                  status = 'completed',
                  paused_at = NULL,
                  note = COALESCE(NULLIF(%s, ''), note)
            WHERE id = %s
              AND user_id = %s
              AND status = 'active'""",
        (now_iso, elapsed_minutes, note, session_id, user_id),
    ).rowcount
    conn.commit()

    if not updated:
        return jsonify({
            "success": True,
            "already": "completed",
            "session_id": session_id,
            "message": "This Focus session was already completed.",
        }), 200

    try:
        achievements.check_achievements(user_id)
    except Exception:
        current_app.logger.exception(
            "Achievement evaluation failed after focus completion; user_id=%s",
            user_id,
        )
    _refresh_profile(conn, user_id)

    return jsonify({
        "success": True,
        "session_id": session_id,
        "minutes": elapsed_minutes,
        "message": "Focus session completed successfully.",
        "memory_review": _memory_review_prompt(conn, user_id, row["task_id"]),
    })


def _memory_review_prompt(conn, user_id, task_id):
    """Cognitive Engine v3: if the session's task is an FSRS memory unit, ask for a 1-tap rating."""
    if not task_id:
        return None
    try:
        import fsrs_scheduler
        state = fsrs_scheduler.get_state(conn, user_id, task_id)
    except Exception:  # noqa: BLE001 - the session is already saved; the prompt is optional
        conn.rollback()
        current_app.logger.exception("FSRS lookup failed after focus completion")
        return None
    if state is None:
        return None
    return {"task_id": task_id, "title": state["title"], "ratings": ["again", "hard", "good", "easy"]}


@focus_bp.route("/focus/abandon", methods=["POST"])
def abandon_focus():
    user_id = get_authenticated_user_id()
    if user_id is None:
        return _json_error("Unauthorized access.", "AUTH_REQUIRED", 401)

    data = (
        request.get_json(silent=True)
        if request.is_json
        else request.form
    ) or {}

    try:
        session_id = int(data.get("session_id"))
    except (TypeError, ValueError):
        return _json_error(
            "A valid focus session ID is required.",
            "INVALID_SESSION_ID",
            400,
        )

    conn = db.get_db()
    changed = conn.execute(
        """UPDATE focus_sessions
              SET status = 'abandoned',
                  completed_at = %s,
                  paused_at = NULL,
                  total_paused_seconds = total_paused_seconds + CASE WHEN paused_at IS NULL THEN 0
                      ELSE GREATEST(0, EXTRACT(EPOCH FROM (%s::timestamp - paused_at))::int) END,
                  outcome = 'abandoned'
            WHERE id = %s
              AND user_id = %s
              AND status = 'active'""",
        (
            _utc_now().strftime("%Y-%m-%d %H:%M:%S"),
            _utc_now().strftime("%Y-%m-%d %H:%M:%S"),
            session_id,
            user_id,
        ),
    ).rowcount
    conn.commit()
    if changed:
        _refresh_profile(conn, user_id)   # abandoned sessions feed the energy curve

    if not changed:
        existing = conn.execute(
            "SELECT status FROM focus_sessions WHERE id = %s AND user_id = %s",
            (session_id, user_id),
        ).fetchone()

        if existing and existing["status"] in ("completed", "abandoned"):
            return jsonify({
                "success": True,
                "already": existing["status"],
                "session_id": session_id,
                "message": (
                    f"This Focus session was already {existing['status']}."
                ),
            }), 200

        return _json_error(
            "Focus session was not active.",
            "SESSION_NOT_ACTIVE",
            409,
        )

    return jsonify({
        "success": True,
        "session_id": session_id,
        "status": "abandoned",
    })


@focus_bp.route("/focus/resume", methods=["POST"])
def resume_focus():
    user_id = get_authenticated_user_id()
    if user_id is None:
        return _json_error("Unauthorized access.", "AUTH_REQUIRED", 401)

    data = (
        request.get_json(silent=True)
        if request.is_json
        else request.form
    ) or {}

    try:
        session_id = int(data.get("session_id"))
    except (TypeError, ValueError):
        return _json_error(
            "A valid focus session ID is required.",
            "INVALID_SESSION_ID",
            400,
        )

    conn = db.get_db()
    row = conn.execute(
        """SELECT id, paused_at
             FROM focus_sessions
            WHERE id = %s
              AND user_id = %s
              AND status = 'active'""",
        (session_id, user_id),
    ).fetchone()

    if not row:
        return _json_error(
            "Focus session not found or is not active.",
            "SESSION_NOT_FOUND",
            404,
        )

    if not row["paused_at"]:
        return _json_error(
            "Focus session is not paused.",
            "SESSION_NOT_PAUSED",
            409,
        )

    paused_since = _parse_utc_timestamp(row["paused_at"])
    if paused_since is None:
        return _json_error(
            "Stored pause time is invalid.",
            "SESSION_TIME_INVALID",
            500,
        )

    now = _utc_now()
    paused_seconds = max(
        0,
        int((now - paused_since).total_seconds()),
    )

    updated = conn.execute(
        """UPDATE focus_sessions
              SET paused_at = NULL,
                  total_paused_seconds =
                      COALESCE(total_paused_seconds, 0) + %s
            WHERE id = %s
              AND user_id = %s
              AND status = 'active'
              AND paused_at = %s
        RETURNING total_paused_seconds""",
        (paused_seconds, session_id, user_id, row["paused_at"]),
    ).fetchone()
    conn.commit()
    if updated is None:         # another tab resumed or ended it first: the pause is counted once
        return _json_error(
            "Focus session is not paused.",
            "SESSION_NOT_PAUSED",
            409,
        )

    return jsonify({
        "success": True,
        "session_id": session_id,
        "resumed_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "paused_seconds": paused_seconds,
        "total_paused_seconds": updated["total_paused_seconds"],
    })


@focus_bp.route("/focus/notes", methods=["GET"])
def get_focus_notes():
    user_id = get_authenticated_user_id()
    if user_id is None:
        return _json_error("Unauthorized access.", "AUTH_REQUIRED", 401)

    row = db.get_db().execute(
        "SELECT focus_notes FROM users WHERE id = %s",
        (user_id,),
    ).fetchone()

    note = row["focus_notes"] if row else ""
    return jsonify({"note": note or ""})


@focus_bp.route("/focus/notes", methods=["POST"])
def save_focus_notes():
    user_id = get_authenticated_user_id()
    if user_id is None:
        return _json_error("Unauthorized access.", "AUTH_REQUIRED", 401)

    data = (
        request.get_json(silent=True)
        if request.is_json
        else request.form
    ) or {}

    note = str(data.get("note", ""))
    if len(note) > 10_000:
        return _json_error(
            "Note exceeds maximum length of 10 000 characters.",
            "NOTE_TOO_LONG",
            400,
        )

    conn = db.get_db()
    conn.execute(
        "UPDATE users SET focus_notes = %s WHERE id = %s",
        (note, user_id),
    )
    conn.commit()

    return jsonify({"success": True, "note": note})


@focus_bp.route(
    "/focus/session/<int:session_id>/note",
    methods=["GET", "POST"],
)
def focus_session_note(session_id):
    user_id = get_authenticated_user_id()
    if user_id is None:
        return _json_error("Unauthorized access.", "AUTH_REQUIRED", 401)

    conn = db.get_db()
    row = conn.execute(
        """SELECT id, note
             FROM focus_sessions
            WHERE id = %s AND user_id = %s""",
        (session_id, user_id),
    ).fetchone()

    if not row:
        return _json_error(
            "Focus session not found.",
            "SESSION_NOT_FOUND",
            404,
        )

    if request.method == "GET":
        return jsonify({
            "session_id": session_id,
            "note": row["note"] or "",
        })

    data = (
        request.get_json(silent=True)
        if request.is_json
        else request.form
    ) or {}

    note = str(data.get("note", ""))
    if len(note) > 10_000:
        return _json_error(
            "Note exceeds maximum length of 10 000 characters.",
            "NOTE_TOO_LONG",
            400,
        )

    conn.execute(
        """UPDATE focus_sessions
              SET note = %s
            WHERE id = %s AND user_id = %s""",
        (note, session_id, user_id),
    )
    conn.commit()

    return jsonify({
        "success": True,
        "session_id": session_id,
        "note": note,
    })


@focus_bp.route("/get_study_stats")
def get_study_stats():
    user_id = get_authenticated_user_id()
    if user_id is None:
        return _json_error("Unauthorized access.", "AUTH_REQUIRED", 401)

    user_tz = _get_user_timezone(user_id)
    today_user = datetime.now(user_tz).date()
    today_start_utc, today_end_utc = _user_day_utc_bounds(
        user_id, today_user
    )

    seven_days_ago_user = today_user - timedelta(days=6)
    week_start_utc, _ = _user_day_utc_bounds(
        user_id, seven_days_ago_user
    )

    conn = db.get_db()
    stats = conn.execute(
        """SELECT
               COALESCE(
                   SUM(
                       CASE
                           WHEN completed_at >= %s AND completed_at < %s
                           THEN duration_minutes ELSE 0
                       END
                   ), 0
               ) AS today_minutes,
               COALESCE(
                   SUM(
                       CASE
                           WHEN completed_at >= %s
                           THEN duration_minutes ELSE 0
                       END
                   ), 0
               ) AS weekly_minutes,
               COUNT(*) AS total_sessions,
               COALESCE(SUM(duration_minutes), 0) AS total_minutes
             FROM focus_sessions
            WHERE user_id = %s AND status = 'completed'""",
        (today_start_utc, today_end_utc, week_start_utc, user_id),
    ).fetchone()

    streak = streaks.calculate_streaks(user_id)

    return jsonify({
        "today_minutes": stats["today_minutes"],
        "weekly_minutes": stats["weekly_minutes"],
        "total_sessions": stats["total_sessions"],
        "total_minutes": stats["total_minutes"],
        "current_streak": streak["current_streak"],
        "best_streak": streak["best_streak"],
    })


@focus_bp.route("/get_recent_sessions")
def get_recent_sessions():
    user_id = get_authenticated_user_id()
    if user_id is None:
        return _json_error("Unauthorized access.", "AUTH_REQUIRED", 401)

    user_tz = _get_user_timezone(user_id)
    rows = db.get_db().execute(
        """SELECT fs.id,
                  fs.duration_minutes AS minutes,
                  fs.completed_at,
                  fs.task_id,
                  fs.mode,
                  fs.note,
                  COALESCE(pt.title, 'General Focus') AS task
             FROM focus_sessions fs
             LEFT JOIN planner_tasks pt
               ON pt.id = fs.task_id AND pt.user_id = fs.user_id
            WHERE fs.user_id = %s AND fs.status = 'completed'
            ORDER BY fs.completed_at DESC
            LIMIT 5""",
        (user_id,),
    ).fetchall()

    result = []
    for row in rows:
        completed_at_str = row["completed_at"]

        if completed_at_str:
            completed_at = _parse_utc_timestamp(completed_at_str)
            if completed_at:
                completed_at_str = completed_at.astimezone(
                    user_tz
                ).isoformat()

        result.append({
            "id": row["id"],
            "task": row["task"],
            "mode": row["mode"] or "focus",
            "minutes": row["minutes"],
            "completed_at": completed_at_str,
            "task_id": row["task_id"],
            "note": row["note"] or "",
        })

    return jsonify(result)

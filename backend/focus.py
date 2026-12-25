from datetime import datetime, timedelta, timezone

from flask import (
    Blueprint,
    current_app,
    jsonify,
    render_template,
    request,
)

from psycopg.errors import UniqueViolation

import achievements
import db
import milestones
import settings_store
import streaks
from api import api_error, sent_fields, whole_number
from auth import require_auth, require_auth_json, require_auth_page
from timezones import day_bounds, parse_utc, to_local, user_zone, utc_iso, utc_text, week_start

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


def _note_refusal(note):
    """The answer to a note that is too long, else None."""
    if len(note) > 10_000:
        return api_error("Note exceeds maximum length of 10 000 characters.", "NOTE_TOO_LONG", 400)
    return None


@focus_bp.route("/study")
@focus_bp.route("/focus")
@require_auth_page
def study(user_id):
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
    )


def clock_now():
    """The server's time, sent along with a session: two devices with different clocks then show the same time left."""
    return utc_iso(datetime.now(timezone.utc))


def running(conn, user_id):
    """The session that is going on, or None. Every page shows it (partials/focus_pill.html)."""
    row = conn.execute(
        """SELECT s.id, s.started_at, s.paused_at, s.total_paused_seconds, s.mode, s.task_id, s.planned_minutes,
                  s.pause_count, s.extended_minutes, s.est_minutes, s.calibrated_minutes, t.title
             FROM focus_sessions s LEFT JOIN planner_tasks t ON t.id = s.task_id AND t.user_id = s.user_id
            WHERE s.user_id = %s AND s.status = 'active'
            ORDER BY s.id DESC
            LIMIT 1""",
        (user_id,),
    ).fetchone()
    if not row:
        return None
    return {
        "id": row["id"],
        "started_at": utc_iso(row["started_at"]),
        "paused_at": utc_iso(row["paused_at"]),
        "total_paused_seconds": row["total_paused_seconds"] or 0,
        "mode": row["mode"] or "pomodoro",
        "task_id": row["task_id"],
        "title": row["title"],
        "planned_minutes": row["planned_minutes"],
        "pause_count": row["pause_count"] or 0,
        "extended_minutes": row["extended_minutes"] or 0,
        "est_minutes": row["est_minutes"],
        "calibrated_minutes": row["calibrated_minutes"],
        "now": clock_now(),
    }


@focus_bp.route("/focus/active", methods=["GET"])
@require_auth_json
def get_active_focus_session(user_id):
    return jsonify({"active": running(db.get_db(), user_id)})


@focus_bp.route("/focus/start", methods=["POST"])
@require_auth
def start_focus(user_id):
    data = sent_fields()

    mode = str(data.get("mode", "pomodoro")).strip().lower()[:30]
    mode = mode or "pomodoro"
    if mode not in ALLOWED_FOCUS_MODES:
        mode = "pomodoro"

    planned_minutes = whole_number(data.get("planned_minutes"))
    if planned_minutes is not None and not 1 <= planned_minutes <= 600:
        planned_minutes = None
    if mode == "flowtime":
        planned_minutes = None

    task_id = data.get("task_id")
    if task_id in (None, "", "0", 0):
        task_id = None
    else:
        task_id = whole_number(task_id)
        if task_id is None:
            return api_error("Invalid task ID.", "INVALID_TASK_ID", 400)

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
            return api_error(
                "Task not found or permission denied.",
                "TASK_NOT_FOUND",
                404,
            )

    conn = db.get_db()
    now = datetime.now(timezone.utc)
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
            utc_text(now),
            user_id,
            utc_text(now - timedelta(hours=STALE_SESSION_HOURS)),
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
        return api_error(
            "A Focus session is already active.",
            "FOCUS_ALREADY_ACTIVE",
            409,
        )

    now_iso = utc_iso(now)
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
             utc_text(now)),
        )
        conn.commit()
    except UniqueViolation:
        # Two tabs started a session at the same moment.
        conn.rollback()
        return api_error(
            "A Focus session is already active.",
            "FOCUS_ALREADY_ACTIVE",
            409,
        )

    return jsonify({
        "success": True,
        "session_id": cursor.fetchone()["id"],
        "started_at": now_iso,
        "now": clock_now(),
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
        tz = user_zone(conn, user_id)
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
        import telemetry_engine
        telemetry_engine.get_profile(conn, user_id, tz=user_zone(conn, user_id))
        conn.commit()
    except Exception:  # noqa: BLE001
        conn.rollback()
        current_app.logger.exception("Velocity profile refresh failed; user_id=%s", user_id)


@focus_bp.route("/focus/pause", methods=["POST"])
@require_auth
def pause_focus(user_id):
    session_id = whole_number(sent_fields().get("session_id"))
    if session_id is None:
        return api_error("A valid focus session ID is required.", "INVALID_SESSION_ID", 400)

    conn = db.get_db()
    now_iso = utc_iso(datetime.now(timezone.utc))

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
        return api_error(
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
@require_auth
def complete_focus(user_id):
    data = sent_fields()
    note = str(data.get("note", "")).strip()
    refusal = _note_refusal(note)
    if refusal:
        return refusal

    session_id = whole_number(data.get("session_id"))
    if session_id is None:
        return api_error("A valid focus session ID is required.", "INVALID_SESSION_ID", 400)

    conn = db.get_db()
    row = conn.execute(
        """SELECT id, task_id, started_at, status, paused_at, mode,
                  total_paused_seconds, duration_minutes, planned_minutes, calibrated_minutes
             FROM focus_sessions
            WHERE id = %s AND user_id = %s""",
        (session_id, user_id),
    ).fetchone()

    if not row:
        return api_error(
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

    now = datetime.now(timezone.utc)
    total_paused_seconds = row["total_paused_seconds"] or 0
    if row["paused_at"]:
        total_paused_seconds += max(0, (now - parse_utc(row["paused_at"])).total_seconds())

    elapsed_seconds = max(
        0,
        (now - parse_utc(row["started_at"])).total_seconds() - total_paused_seconds,
    )
    # A completion replayed after a network outage carries the tab's own active time; it can
    # only lower the credit (the server clock stays the ceiling).
    client_seconds = whole_number(data.get("client_active_seconds"))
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

    updated = conn.execute(
        """UPDATE focus_sessions
              SET completed_at = %s,
                  duration_minutes = %s,
                  status = 'completed',
                  paused_at = NULL,
                  total_paused_seconds = total_paused_seconds + CASE WHEN paused_at IS NULL THEN 0
                      ELSE GREATEST(0, EXTRACT(EPOCH FROM (%s::timestamp - paused_at))::int) END,
                  note = COALESCE(NULLIF(%s, ''), note)
            WHERE id = %s
              AND user_id = %s
              AND status = 'active'""",
        (utc_iso(now), elapsed_minutes, utc_text(now), note, session_id, user_id),
    ).rowcount
    if updated:
        milestones.reach(conn, user_id, "first_focus_session")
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
@require_auth
def abandon_focus(user_id):
    session_id = whole_number(sent_fields().get("session_id"))
    if session_id is None:
        return api_error("A valid focus session ID is required.", "INVALID_SESSION_ID", 400)

    conn = db.get_db()
    now = utc_text(datetime.now(timezone.utc))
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
            now,
            now,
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

        return api_error(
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
@require_auth
def resume_focus(user_id):
    session_id = whole_number(sent_fields().get("session_id"))
    if session_id is None:
        return api_error("A valid focus session ID is required.", "INVALID_SESSION_ID", 400)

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
        return api_error(
            "Focus session not found or is not active.",
            "SESSION_NOT_FOUND",
            404,
        )

    if not row["paused_at"]:
        return api_error(
            "Focus session is not paused.",
            "SESSION_NOT_PAUSED",
            409,
        )

    now = datetime.now(timezone.utc)
    paused_seconds = max(0, int((now - parse_utc(row["paused_at"])).total_seconds()))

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
        return api_error(
            "Focus session is not paused.",
            "SESSION_NOT_PAUSED",
            409,
        )

    return jsonify({
        "success": True,
        "session_id": session_id,
        "resumed_at": utc_iso(now),
        "paused_seconds": paused_seconds,
        "total_paused_seconds": updated["total_paused_seconds"],
    })


@focus_bp.route("/focus/notes", methods=["GET"])
@require_auth_json
def get_focus_notes(user_id):
    row = db.get_db().execute(
        "SELECT focus_notes FROM users WHERE id = %s",
        (user_id,),
    ).fetchone()

    note = row["focus_notes"] if row else ""
    return jsonify({"note": note or ""})


@focus_bp.route("/focus/notes", methods=["POST"])
@require_auth
def save_focus_notes(user_id):
    note = str(sent_fields().get("note", ""))
    refusal = _note_refusal(note)
    if refusal:
        return refusal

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
@require_auth_json
def focus_session_note(user_id, session_id):
    conn = db.get_db()
    row = conn.execute(
        """SELECT id, note
             FROM focus_sessions
            WHERE id = %s AND user_id = %s""",
        (session_id, user_id),
    ).fetchone()

    if not row:
        return api_error(
            "Focus session not found.",
            "SESSION_NOT_FOUND",
            404,
        )

    if request.method == "GET":
        return jsonify({
            "session_id": session_id,
            "note": row["note"] or "",
        })

    note = str(sent_fields().get("note", ""))
    refusal = _note_refusal(note)
    if refusal:
        return refusal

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
@require_auth_json
def get_study_stats(user_id):
    conn = db.get_db()
    user_tz = user_zone(conn, user_id)
    now = datetime.now(user_tz)
    today_start_utc, today_end_utc = day_bounds(now.date(), user_tz)
    first_day = week_start(now.date(), settings_store.get_settings(conn, user_id)["week_start"])
    week_start_utc, _ = day_bounds(first_day, user_tz)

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

    streak = streaks.of_student(conn, user_id, now)

    return jsonify({
        "today_minutes": stats["today_minutes"],
        "weekly_minutes": stats["weekly_minutes"],
        "total_sessions": stats["total_sessions"],
        "total_minutes": stats["total_minutes"],
        "current_streak": streak["current"],
        "best_streak": streak["best"],
    })


@focus_bp.route("/get_recent_sessions")
@require_auth_json
def get_recent_sessions(user_id):
    conn = db.get_db()
    user_tz = user_zone(conn, user_id)
    rows = conn.execute(
        """SELECT fs.id,
                  fs.duration_minutes AS minutes,
                  fs.completed_at,
                  fs.task_id,
                  fs.mode,
                  fs.note,
                  COALESCE(pt.title, 'General focus') AS task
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
        ended = to_local(row["completed_at"], user_tz)
        result.append({
            "id": row["id"],
            "task": row["task"],
            "mode": row["mode"] or "focus",
            "minutes": row["minutes"],
            "completed_at": ended.isoformat() if ended else None,
            "task_id": row["task_id"],
            "note": row["note"] or "",
        })

    return jsonify(result)

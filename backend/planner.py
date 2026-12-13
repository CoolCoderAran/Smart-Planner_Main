from datetime import datetime, timedelta, timezone
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from flask import Blueprint, jsonify, render_template, request, redirect

import achievements
from auth import require_auth, require_owned_row
from db import get_db

planner_bp = Blueprint("planner", __name__, url_prefix="/planner")
MAX_BATCH_TASKS = 100
MAX_TITLE_LENGTH = 255


def _get_user_timezone(user_id):
    row = get_db().execute(
        "SELECT timezone FROM users WHERE id = %s",
        (user_id,),
    ).fetchone()
    try:
        return ZoneInfo(row["timezone"] if row and row["timezone"] else "UTC")
    except ZoneInfoNotFoundError:
        return timezone.utc


def _user_today_date(user_id=None):
    tz = _get_user_timezone(user_id) if user_id else timezone.utc
    return datetime.now(tz).date()


def _utc_today(user_id=None):
    return _user_today_date(user_id).isoformat()


def api_error(message, code, status):
    return jsonify({"error": message, "code": code}), status


def parse_natural_language_input(title_str, user_id=None):
    """
    Parses Todoist-style shortcuts inside task titles:
    - Priority: p1 (High), p2 (Medium), p3 (Low)
    - Relative dates: 'today', 'tomorrow'
    """
    priority = 2
    due_date = None
    due_time = "23:59"

    prio_match = re.search(r'\b[pP]([1-3])\b', title_str)
    if prio_match:
        priority = int(prio_match.group(1))
        title_str = re.sub(r'\b[pP][1-3]\b', '', title_str)

    lower_title = title_str.lower()
    today_dt = _user_today_date(user_id)
    if "today" in lower_title:
        due_date = today_dt.isoformat()
        title_str = re.sub(r'\btoday\b', '', title_str, flags=re.IGNORECASE)
    elif "tomorrow" in lower_title:
        due_date = (today_dt + timedelta(days=1)).isoformat()
        title_str = re.sub(r'\btomorrow\b', '', title_str, flags=re.IGNORECASE)

    clean_title = re.sub(r'\s+', ' ', title_str).strip()
    return clean_title, priority, due_date, due_time


def validate_task_input(data, user_id=None):
    raw_title = str(data.get("title", "")).strip()
    if not raw_title:
        return None, "Task title cannot be empty or whitespace."

    clean_title, parsed_prio, parsed_date, parsed_time = parse_natural_language_input(
        raw_title, user_id=user_id
    )
    if not clean_title:
        return None, "Task title must contain text beyond shortcuts."
    if len(clean_title) > MAX_TITLE_LENGTH:
        return None, f"Title exceeds {MAX_TITLE_LENGTH} characters."

    raw_prio = data.get("priority")
    try:
        priority = int(raw_prio) if raw_prio not in (None, "") else parsed_prio
    except (TypeError, ValueError):
        return None, "Priority must be 1 (High), 2 (Medium), or 3 (Low)."

    if priority not in (1, 2, 3):
        return None, "Priority must be 1 (High), 2 (Medium), or 3 (Low)."

    due_date = (data.get("due_date") or parsed_date or "").strip() or None
    if due_date:
        try:
            datetime.strptime(due_date, "%Y-%m-%d")
        except ValueError:
            return None, "Invalid due date format. Expected YYYY-MM-DD."

    due_time = (data.get("due_time") or parsed_time or "23:59").strip()
    if due_time:
        try:
            datetime.strptime(due_time, "%H:%M")
        except ValueError:
            return None, "Invalid due time format. Expected HH:MM."

    raw_est = data.get("estimated_minutes")
    estimated_minutes = None
    if raw_est not in (None, ""):
        try:
            estimated_minutes = int(raw_est)
            if estimated_minutes < 1 or estimated_minutes > 1440:
                return None, "Estimated minutes must be between 0 and 1440."
        except (TypeError, ValueError):
            return None, "Estimated minutes must be an integer."

    return {
        "title": clean_title,
        "notes": str(data.get("notes") or "").strip(),
        "subject": str(data.get("subject") or "").strip()[:100],
        "priority": priority,
        "due_date": due_date,
        "due_time": due_time,
        "estimated_minutes": estimated_minutes,
    }, None


@planner_bp.route("", methods=["GET"])
@require_auth
def planner_index(user_id):
    conn = get_db()
    today = _utc_today(user_id)

    rows = conn.execute(
        """
        SELECT id, parent_id, title, notes, due_date, due_time, subject,
               priority, estimated_minutes, completed, completed_at, position
        FROM planner_tasks
        WHERE user_id = %s AND is_deleted = 0
        ORDER BY completed ASC, position ASC,
                 COALESCE(due_date, '9999-12-31') ASC,
                 priority ASC, id ASC
        """,
        (user_id,),
    ).fetchall()

    tasks = [dict(r) for r in rows]
    subtasks_by_parent = {}
    root_tasks = []

    for task in tasks:
        task["is_overdue"] = bool(
            not task["completed"]
            and task["due_date"]
            and task["due_date"] < today
        )
        if task["parent_id"]:
            subtasks_by_parent.setdefault(task["parent_id"], []).append(task)
        else:
            root_tasks.append(task)

    for task in root_tasks:
        task["subtasks"] = subtasks_by_parent.get(task["id"], [])

    subjects = sorted({t["subject"] for t in root_tasks if t.get("subject")})

    return render_template(
        "planner.html",
        tasks=root_tasks,
        subjects=subjects,
        today=today,
    )


@planner_bp.route("/tasks", methods=["POST"])
@require_auth
def add_task(user_id):
    payload = request.get_json(silent=True) or {}
    cleaned, err = validate_task_input(payload, user_id=user_id)
    if err:
        return api_error(err, "VALIDATION_ERROR", 400)

    conn = get_db()
    cur = conn.execute(
        """
        INSERT INTO planner_tasks
            (user_id, parent_id, title, notes, subject, priority,
             due_date, due_time, estimated_minutes, completed, is_deleted)
        VALUES (%s, NULL, %s, %s, %s, %s, %s, %s, %s, 0, 0)
        RETURNING id
        """,
        (
            user_id,
            cleaned["title"],
            cleaned["notes"],
            cleaned["subject"],
            cleaned["priority"],
            cleaned["due_date"],
            cleaned["due_time"],
            cleaned["estimated_minutes"],
        ),
    )
    new_id = cur.fetchone()["id"]
    conn.commit()

    return jsonify({"id": new_id, **cleaned, "completed": 0, "subtasks": []}), 201


@planner_bp.route("/tasks/<int:task_id>", methods=["PUT", "PATCH"])
@require_auth
def update_task(user_id, task_id):
    conn = get_db()
    existing = require_owned_row(conn, "planner_tasks", task_id, user_id)
    if not existing:
        return api_error("Task not found.", "NOT_FOUND", 404)

    payload = request.get_json(silent=True) or {}
    merged = {**dict(existing), **payload}
    cleaned, err = validate_task_input(merged, user_id=user_id)
    if err:
        return api_error(err, "VALIDATION_ERROR", 400)

    conn.execute(
        """
        UPDATE planner_tasks
        SET title = %s, notes = %s, subject = %s, priority = %s,
            due_date = %s, due_time = %s, estimated_minutes = %s,
            updated_at = CURRENT_TIMESTAMP
        WHERE id = %s AND user_id = %s
        """,
        (
            cleaned["title"],
            cleaned["notes"],
            cleaned["subject"],
            cleaned["priority"],
            cleaned["due_date"],
            cleaned["due_time"],
            cleaned["estimated_minutes"],
            task_id,
            user_id,
        ),
    )
    conn.commit()
    return jsonify({"id": task_id, **cleaned}), 200


@planner_bp.route("/tasks/<int:task_id>/toggle", methods=["POST"])
@require_auth
def toggle_task(user_id, task_id):
    conn = get_db()
    existing = require_owned_row(conn, "planner_tasks", task_id, user_id)
    if not existing:
        return api_error("Task not found.", "NOT_FOUND", 404)

    new_completed = 0 if existing["completed"] else 1
    completed_at = (
        datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        if new_completed
        else None
    )

    conn.execute(
        """
        UPDATE planner_tasks
        SET completed = %s, completed_at = %s, updated_at = CURRENT_TIMESTAMP
        WHERE id = %s AND user_id = %s
        """,
        (new_completed, completed_at, task_id, user_id),
    )
    conn.commit()

    unlocked = []
    if new_completed:
        unlocked = achievements.check_and_award(user_id)

    return jsonify({
        "id": task_id,
        "completed": new_completed,
        "completed_at": completed_at,
        "unlocked_achievements": unlocked,
    }), 200


@planner_bp.route("/tasks/<int:task_id>", methods=["DELETE"])
@require_auth
def delete_task(user_id, task_id):
    conn = get_db()
    existing = require_owned_row(conn, "planner_tasks", task_id, user_id)
    if not existing:
        return api_error("Task not found.", "NOT_FOUND", 404)

    conn.execute(
        """
        UPDATE planner_tasks
        SET is_deleted = 1, updated_at = CURRENT_TIMESTAMP
        WHERE (id = %s OR parent_id = %s) AND user_id = %s
        """,
        (task_id, task_id, user_id),
    )
    conn.commit()
    return jsonify({"deleted": task_id}), 200


@planner_bp.route("/tasks/<int:task_id>/subtasks", methods=["POST"])
@require_auth
def add_subtask(user_id, task_id):
    conn = get_db()
    parent = require_owned_row(conn, "planner_tasks", task_id, user_id)
    if not parent or parent["parent_id"] is not None:
        return api_error("Parent task not found.", "NOT_FOUND", 404)

    payload = request.get_json(silent=True) or {}
    title = str(payload.get("title", "")).strip()
    if not title:
        return api_error("Subtask title cannot be empty.", "VALIDATION_ERROR", 400)

    clean_title, priority, due_date, due_time = parse_natural_language_input(
        title, user_id=user_id
    )
    if not clean_title:
        return api_error("Subtask title must contain text.", "VALIDATION_ERROR", 400)

    cur = conn.execute(
        """
        INSERT INTO planner_tasks
            (user_id, parent_id, title, subject, priority, due_date, due_time, completed, is_deleted)
        VALUES (%s, %s, %s, %s, %s, %s, %s, 0, 0)
        RETURNING id
        """,
        (
            user_id,
            task_id,
            clean_title[:MAX_TITLE_LENGTH],
            parent["subject"] or "",
            priority,
            due_date or parent["due_date"],
            due_time,
        ),
    )
    sub_id = cur.fetchone()["id"]
    conn.commit()

    return jsonify({
        "id": sub_id,
        "parent_id": task_id,
        "title": clean_title[:MAX_TITLE_LENGTH],
        "priority": priority,
        "due_date": due_date or parent["due_date"],
        "completed": 0,
    }), 201


@planner_bp.route("/tasks/batch", methods=["POST"])
@require_auth
def batch_tasks(user_id):
    payload = request.get_json(silent=True) or {}
    action = str(payload.get("action", "")).strip()
    raw_ids = payload.get("task_ids") or []

    if action not in ("complete", "delete", "shift_today"):
        return api_error("Invalid batch action.", "INVALID_ACTION", 400)

    if not isinstance(raw_ids, list) or not raw_ids:
        return api_error("No tasks selected.", "EMPTY_SELECTION", 400)

    if len(raw_ids) > MAX_BATCH_TASKS:
        return api_error(f"Maximum {MAX_BATCH_TASKS} tasks per batch.", "BATCH_TOO_LARGE", 400)

    try:
        task_ids = [int(tid) for tid in raw_ids]
    except (TypeError, ValueError):
        return api_error("Invalid task IDs.", "INVALID_IDS", 400)

    conn = get_db()
    placeholders = ", ".join(["%s"] * len(task_ids))
    now_utc_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    if action == "complete":
        conn.execute(
            f"UPDATE planner_tasks SET completed = 1, completed_at = %s, updated_at = CURRENT_TIMESTAMP WHERE user_id = %s AND id IN ({placeholders})",
            [now_utc_str, user_id, *task_ids],
        )
    elif action == "delete":
        conn.execute(
            f"UPDATE planner_tasks SET is_deleted = 1, updated_at = CURRENT_TIMESTAMP WHERE user_id = %s AND id IN ({placeholders})",
            [user_id, *task_ids],
        )
    elif action == "shift_today":
        conn.execute(
            f"UPDATE planner_tasks SET due_date = %s, updated_at = CURRENT_TIMESTAMP WHERE user_id = %s AND id IN ({placeholders})",
            [_utc_today(user_id), user_id, *task_ids],
        )

    conn.commit()
    return jsonify({"status": "ok", "action": action, "count": len(task_ids)}), 200

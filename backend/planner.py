from datetime import datetime, timedelta, timezone
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from flask import Blueprint, current_app, jsonify, render_template, request, redirect

import achievements
import settings_store
from auth import require_auth, require_owned_row
from db import get_db
from timezones import parse_day

planner_bp = Blueprint("planner", __name__, url_prefix="/planner")
MAX_BATCH_TASKS = 100
MAX_SUBTASK_LEVELS = 20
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


def _check_achievements_safely(user_id):
    """Evaluate achievements without failing an already-committed task action."""
    try:
        if hasattr(achievements, "check_achievements"):
            achievements.check_achievements(user_id)
        elif hasattr(achievements, "check_and_award"):
            achievements.check_and_award(user_id)
    except Exception:
        current_app.logger.exception(
            "Achievement evaluation failed after planner action; user_id=%s",
            user_id,
        )


def parse_natural_language_input(title_str, user_id=None):
    """
    Parses Todoist-style shortcuts inside task titles:
    - Priority: p1 (High), p2 (Medium), p3 (Low)
    - Relative dates: 'today', 'tomorrow'
    """
    priority = 2
    due_date = None
    due_time = None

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

    if due_date:
        due_time = "23:59"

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
        return None, "Task title cannot be empty after shortcuts are removed."

    if len(clean_title) > MAX_TITLE_LENGTH:
        return None, f"Task title exceeds maximum length of {MAX_TITLE_LENGTH} characters."

    task_defaults = settings_store.get_task_defaults(user_id)
    subject = (
        str(data.get("subject") or task_defaults["default_subject"]).strip()[:100]
        or task_defaults["default_subject"]
    )

    # An explicit p1/p2/p3 shortcut typed in the title wins over the form default.
    priority_map = {"1": 1, "2": 2, "3": 3}
    if re.search(r'\b[pP][1-3]\b', raw_title):
        priority = parsed_prio
    else:
        fallback_priority = parsed_prio if "priority" in data else task_defaults["default_priority"]
        priority = priority_map.get(str(data.get("priority", fallback_priority)), fallback_priority)

    raw_minutes = data.get("estimated_minutes", task_defaults["default_task_minutes"])
    try:
        estimated_minutes = int(raw_minutes)
    except (ValueError, TypeError):
        return None, "Estimated duration must be a valid integer."
    if estimated_minutes <= 0 or estimated_minutes > 1440:
        return None, "Estimated minutes must be between 1 and 1440."

    raw_date = str(data.get("due_date") or parsed_date or "").strip()
    if not raw_date:
        due_date = None
    else:
        try:
            due_date = parse_day(raw_date).isoformat()
        except ValueError:
            return None, "Invalid due date format. Expected YYYY-MM-DD."

    raw_time = str(data.get("due_time") or parsed_time or (task_defaults["default_due_time"] if due_date else "")).strip()
    if not raw_time:
        due_time = None
    else:
        try:
            due_time = datetime.strptime(raw_time, "%H:%M").strftime("%H:%M")
        except ValueError:
            return None, "Invalid due time format. Expected HH:MM."

    return {
        "title": clean_title,
        "subject": subject,
        "priority": priority,
        "estimated_minutes": estimated_minutes,
        "due_date": due_date,
        "due_time": due_time,
        # None means "leave existing notes untouched" (e.g. calendar drag-and-drop).
        "notes": (
            str(data.get("notes") or "").strip()[:5000]
            if "notes" in data
            else None
        ),
    }, None


def _family(conn, user_id, task_ids):
    """The ids of these tasks and of every live task below them, however deep."""
    return [r["id"] for r in conn.execute(
        """WITH RECURSIVE family AS (
               SELECT id FROM planner_tasks
                WHERE user_id = %(user)s AND is_deleted = 0 AND id = ANY(%(ids)s)
               UNION
               SELECT t.id FROM planner_tasks t JOIN family f ON t.parent_id = f.id
                WHERE t.user_id = %(user)s AND t.is_deleted = 0)
           SELECT id FROM family""",
        {"user": user_id, "ids": list(task_ids)},
    ).fetchall()]


def _subtasks(conn, user_id, condition="TRUE", params=()):
    """``{parent id: its subtasks}``, each of them with its own ``subtasks``."""
    children = {}
    for row in conn.execute(
        f"""SELECT * FROM planner_tasks
             WHERE user_id = %s AND is_deleted = 0 AND parent_id IS NOT NULL AND {condition}
             ORDER BY completed ASC, priority ASC, id ASC""",
        (user_id, *params),
    ).fetchall():
        task = dict(row, subtasks=children.setdefault(row["id"], []))
        children.setdefault(row["parent_id"], []).append(task)
    return children


def set_completed(conn, user_id, task_ids, done=True):
    """Tick (or untick) tasks and everything below them. What was done before keeps its time."""
    completed_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S") if done else None
    conn.execute(
        """UPDATE planner_tasks
           SET completed = %s, completed_at = %s, updated_at = CURRENT_TIMESTAMP
           WHERE user_id = %s AND id = ANY(%s) AND completed IS DISTINCT FROM %s""",
        (int(done), completed_at, user_id, _family(conn, user_id, task_ids), int(done)),
    )


def _task_response(conn, task_id, user_id):
    row = conn.execute(
        "SELECT * FROM planner_tasks WHERE id = %s AND user_id = %s",
        (task_id, user_id),
    ).fetchone()
    if not row:
        return None
    result = dict(row)
    below = _subtasks(conn, user_id, "id = ANY(%s)", (_family(conn, user_id, [task_id]),))
    result["subtasks"] = below.get(task_id, [])
    return result


def load_index_tasks(conn, user_id):
    """Top-level tasks with nested subtasks and an is_overdue flag (the Planner's task list)."""
    raw_tasks = conn.execute(
        """SELECT * FROM planner_tasks
           WHERE user_id = %s AND is_deleted = 0 AND parent_id IS NULL
           ORDER BY completed ASC,
                    COALESCE(due_date, '9999-12-31') ASC,
                    priority ASC,
                    COALESCE(due_time, '23:59') ASC,
                    id ASC""",
        (user_id,),
    ).fetchall()

    tasks = []
    subtasks = _subtasks(conn, user_id)
    today = _utc_today(user_id)
    for task in raw_tasks:
        item = dict(task)
        item["is_overdue"] = bool(
            not item["completed"]
            and item.get("due_date")
            and item["due_date"] < today
        )
        item["subtasks"] = subtasks.get(task["id"], [])
        tasks.append(item)
    return tasks


@planner_bp.route("", methods=["GET"], strict_slashes=False)
@require_auth
def planner_index(user_id):
    conn = get_db()
    tasks = load_index_tasks(conn, user_id)
    today = _utc_today(user_id)
    if request.headers.get("X-Requested-With") == "XMLHttpRequest" or request.args.get("json") == "1":
        return jsonify({"tasks": tasks})

    username_row = conn.execute("SELECT username FROM users WHERE id = %s", (user_id,)).fetchone()
    username = username_row["username"] if username_row else ""
    import planner_view  # local import: planner_view builds on this module
    return render_template(
        "planner.html",
        tasks=tasks,
        username=username,
        today_date=today,
        view=planner_view.build_view(conn, user_id, tasks),
    )


@planner_bp.route("/add", methods=["POST"])
@require_auth
def add_task(user_id):
    payload = request.get_json(silent=True) or {}
    validated, error = validate_task_input(payload, user_id=user_id)
    if error:
        return api_error(error, "VALIDATION_ERROR", 400)

    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        """INSERT INTO planner_tasks
           (user_id, title, subject, due_date, due_time, estimated_minutes, priority, notes, completed, is_deleted)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 0, 0)
           RETURNING id""",
        (
            user_id,
            validated["title"],
            validated["subject"],
            validated["due_date"],
            validated["due_time"],
            validated["estimated_minutes"],
            validated["priority"],
            validated["notes"] or "",
        ),
    )
    task_id = cursor.fetchone()["id"]
    conn.commit()

    _check_achievements_safely(user_id)
    return jsonify({"success": True, "task": _task_response(conn, task_id, user_id)}), 201


@planner_bp.route("/update/<int:task_id>", methods=["POST"])
@require_auth
def update_task(user_id, task_id):
    payload = request.get_json(silent=True) or {}
    conn = get_db()

    row = require_owned_row(conn, "planner_tasks", task_id, user_id)
    if not row or row["is_deleted"]:
        return api_error("Task not found.", "TASK_NOT_FOUND", 404)

    validated, error = validate_task_input(payload, user_id=user_id)
    if error:
        return api_error(error, "VALIDATION_ERROR", 400)

    changed = conn.execute(
        """UPDATE planner_tasks
           SET title = %s, subject = %s, due_date = %s, due_time = %s,
               estimated_minutes = %s, priority = %s, notes = COALESCE(%s, notes),
               updated_at = CURRENT_TIMESTAMP
           WHERE id = %s AND user_id = %s AND is_deleted = 0""",
        (
            validated["title"],
            validated["subject"],
            validated["due_date"],
            validated["due_time"],
            validated["estimated_minutes"],
            validated["priority"],
            validated["notes"],
            task_id,
            user_id,
        ),
    ).rowcount
    conn.commit()
    if not changed:         # deleted in another tab since we looked
        return api_error("Task not found.", "TASK_NOT_FOUND", 404)
    return jsonify({"success": True, "task": _task_response(conn, task_id, user_id)})


@planner_bp.route("/toggle/<int:task_id>", methods=["POST"])
@require_auth
def toggle_task(user_id, task_id):
    conn = get_db()
    row = require_owned_row(conn, "planner_tasks", task_id, user_id)
    if not row or row["is_deleted"]:
        return api_error("Task not found.", "TASK_NOT_FOUND", 404)

    done = not row["completed"]
    set_completed(conn, user_id, [task_id], done)
    if done:
        _spawn_next_occurrence(conn, user_id, row)

    conn.commit()
    _check_achievements_safely(user_id)

    if request.is_json or request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return jsonify({"success": True, "task": _task_response(conn, task_id, user_id)})

    return redirect(request.referrer or "/dashboard")


def _spawn_next_occurrence(conn, user_id, row):
    """Completing a recurring top-level task ("every mon/wed") creates its next occurrence once."""
    recurrence = row.get("recurrence") if hasattr(row, "get") else None
    if not recurrence or row["parent_id"] is not None:
        return None
    import planner_nlp
    today = _user_today_date(user_id)
    try:
        base = datetime.strptime(str(row["due_date"])[:10], "%Y-%m-%d").date() if row["due_date"] else today
    except ValueError:
        base = today
    next_date = planner_nlp.next_occurrence(recurrence, max(base, today) + timedelta(days=1)).isoformat()
    exists = conn.execute(
        """SELECT 1 FROM planner_tasks WHERE user_id = %s AND title = %s AND recurrence = %s AND due_date = %s
              AND is_deleted = 0 AND completed = 0 AND parent_id IS NULL""",
        (user_id, row["title"], recurrence, next_date),
    ).fetchone()
    if exists:
        return None
    return conn.execute(
        """INSERT INTO planner_tasks (user_id, title, subject, due_date, due_time, estimated_minutes, priority,
                                      notes, recurrence, sort_order, completed, is_deleted)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 0, 0) RETURNING id""",
        (user_id, row["title"], row["subject"], next_date, row["due_time"] or "23:59", row["estimated_minutes"],
         row["priority"], row["notes"] or "", recurrence, row.get("sort_order")),
    ).fetchone()["id"]


@planner_bp.route("/delete/<int:task_id>", methods=["POST", "DELETE"])
@require_auth
def delete_task(user_id, task_id):
    conn = get_db()
    row = require_owned_row(conn, "planner_tasks", task_id, user_id)
    if not row or row["is_deleted"]:
        return api_error("Task not found.", "TASK_NOT_FOUND", 404)

    conn.execute(
        """UPDATE planner_tasks
           SET is_deleted = 1, updated_at = CURRENT_TIMESTAMP
           WHERE user_id = %s AND id = ANY(%s)""",
        (user_id, _family(conn, user_id, [task_id])),
    )
    conn.commit()
    return jsonify({"success": True, "message": "Task deleted successfully."})


def _level(conn, user_id, task_id):
    """0 for a task of its own, 1 for its subtask, and so on (counted no further than the limit)."""
    return conn.execute(
        """WITH RECURSIVE up AS (
               SELECT parent_id, 0 AS level FROM planner_tasks WHERE id = %(id)s AND user_id = %(user)s
               UNION ALL
               SELECT t.parent_id, up.level + 1 FROM planner_tasks t JOIN up ON t.id = up.parent_id
                WHERE t.user_id = %(user)s AND up.level < %(most)s)
           SELECT MAX(level) AS level FROM up""",
        {"id": task_id, "user": user_id, "most": MAX_SUBTASK_LEVELS},
    ).fetchone()["level"]


@planner_bp.route("/subtask/add", methods=["POST"])
@require_auth
def add_subtask(user_id):
    payload = request.get_json(silent=True) or {}
    parent_id = payload.get("parent_id")

    try:
        parent_id = int(parent_id)
    except (TypeError, ValueError):
        return api_error("A valid parent task ID is required.", "INVALID_PARENT_ID", 400)

    title = str(payload.get("title", "")).strip()
    if not title:
        return api_error("Subtask title is required.", "TITLE_REQUIRED", 400)

    conn = get_db()
    parent = conn.execute(
        "SELECT id, subject, due_date, due_time, priority FROM planner_tasks WHERE id = %s AND user_id = %s AND is_deleted = 0",
        (parent_id, user_id),
    ).fetchone()

    if not parent:
        return api_error("Parent task not found.", "PARENT_TASK_NOT_FOUND", 404)
    if _level(conn, user_id, parent_id) >= MAX_SUBTASK_LEVELS:
        return api_error(f"Subtasks can be nested {MAX_SUBTASK_LEVELS} levels deep.", "TOO_DEEP", 400)

    clean_title, priority, due_date, due_time = parse_natural_language_input(
        title, user_id=user_id
    )
    if not clean_title:
        return api_error("Subtask title cannot be empty after shortcuts are removed.", "TITLE_REQUIRED", 400)
    if len(clean_title) > MAX_TITLE_LENGTH:
        return api_error(
            f"Subtask title exceeds maximum length of {MAX_TITLE_LENGTH} characters.",
            "TITLE_TOO_LONG",
            400,
        )

    cursor = conn.execute(
        """INSERT INTO planner_tasks (
            user_id, parent_id, title, subject, due_date, due_time,
            estimated_minutes, priority, completed, is_deleted
        ) VALUES (%s, %s, %s, %s, %s, %s, 15, %s, 0, 0)
        RETURNING id""",
        (
            user_id,
            parent_id,
            clean_title,
            parent["subject"],
            due_date or parent["due_date"],
            due_time or parent["due_time"],
            priority,
        ),
    )
    conn.commit()
    return jsonify({"success": True, "task": _task_response(conn, cursor.fetchone()["id"], user_id)}), 201


@planner_bp.route("/batch", methods=["POST"])
@require_auth
def batch_tasks(user_id):
    payload = request.get_json(silent=True) or {}
    action = str(payload.get("action", "")).strip().lower()
    task_ids = payload.get("task_ids", [])

    if action not in {"complete", "delete", "shift_today"}:
        return api_error("Unsupported batch action.", "INVALID_BATCH_ACTION", 400)

    if not isinstance(task_ids, list) or not task_ids:
        return api_error("At least one task ID is required.", "TASK_IDS_REQUIRED", 400)

    if len(task_ids) > MAX_BATCH_TASKS:
        return api_error(f"Maximum {MAX_BATCH_TASKS} tasks per batch.", "BATCH_TOO_LARGE", 400)

    try:
        task_ids = list({int(tid) for tid in task_ids})
    except (TypeError, ValueError):
        return api_error("Task IDs must be integers.", "INVALID_TASK_IDS", 400)

    conn = get_db()
    placeholders = ",".join("%s" for _ in task_ids)

    owned_rows = conn.execute(
        f"SELECT * FROM planner_tasks WHERE user_id = %s AND is_deleted = 0 AND id IN ({placeholders})",
        [user_id, *task_ids],
    ).fetchall()

    if len(owned_rows) != len(task_ids):
        return api_error("One or more tasks were not found.", "TASK_NOT_FOUND", 404)

    if action == "complete":
        set_completed(conn, user_id, task_ids)
        for row in owned_rows:
            if not row["completed"]:
                _spawn_next_occurrence(conn, user_id, row)
    elif action == "delete":
        conn.execute(
            "UPDATE planner_tasks SET is_deleted = 1, updated_at = CURRENT_TIMESTAMP WHERE user_id = %s AND id = ANY(%s)",
            (user_id, _family(conn, user_id, task_ids)),
        )
    elif action == "shift_today":
        conn.execute(
            f"UPDATE planner_tasks SET due_date = %s, updated_at = CURRENT_TIMESTAMP WHERE user_id = %s AND id IN ({placeholders})",
            [_utc_today(user_id), user_id, *task_ids],
        )

    conn.commit()
    _check_achievements_safely(user_id)
    return jsonify({"success": True, "action": action, "updated": len(task_ids)})







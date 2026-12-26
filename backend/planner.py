from datetime import datetime, timedelta, timezone
from itertools import chain
import re
from flask import Blueprint, current_app, jsonify, render_template, request, redirect
from itsdangerous import BadData, URLSafeSerializer
from psycopg import sql

import achievements
import milestones
import planner_nlp
import settings_store
from api import api_error, json_body, truthy, wants_json, whole_number
from auth import require_auth
from db import get_db
from timezones import parse_day, user_zone, utc_text

planner_bp = Blueprint("planner", __name__, url_prefix="/planner")
MAX_BATCH_TASKS = 100
MAX_UNDO_TASKS = 5_000          # a batch with everything below it
MAX_SUBTASK_LEVELS = 20
MAX_TITLE_LENGTH = 255
MAX_NOTES_LENGTH = 20_000       # every check-in after a focus session may add a line
RECURRENCE_RE = re.compile(r"^(daily|weekly:(mon|tue|wed|thu|fri|sat|sun)(,(mon|tue|wed|thu|fri|sat|sun)){0,6})$")
EDITABLE = ("title", "subject", "priority", "estimated_minutes", "due_date", "due_time", "notes", "recurrence")
# What a step has in common with its task, until the student gives it something of its own.
TOGETHER = (("due_date", "due_time"), ("priority",), ("subject",))
GO_ALONG = tuple(chain(*TOGETHER))


def _user_today_date(user_id):
    return datetime.now(user_zone(get_db(), user_id)).date()


def _check_achievements_safely(user_id):
    """Evaluate achievements without failing an already-committed task action."""
    try:
        achievements.check_achievements(user_id)
    except Exception:
        current_app.logger.exception(
            "Achievement evaluation failed after planner action; user_id=%s",
            user_id,
        )


def validate_task_input(data, user_id):
    """The columns of a task out of the fields of a form, or what is wrong with them. The title stays as it is: words such as
    "tomorrow" and "p1" are only read by the bars for new tasks, which show what they have understood (planner_nlp)."""
    title = " ".join(str(data.get("title") or "").split())
    if not title:
        return None, "Task title cannot be empty or whitespace."
    if len(title) > MAX_TITLE_LENGTH:
        return None, f"Task title exceeds maximum length of {MAX_TITLE_LENGTH} characters."
    defaults = settings_store.get_task_defaults(user_id)

    estimated_minutes = whole_number(data.get("estimated_minutes", defaults["default_task_minutes"]))
    if estimated_minutes is None:
        return None, "Estimated duration must be a valid integer."
    if not 0 < estimated_minutes <= 1440:
        return None, "Estimated minutes must be between 1 and 1440."

    recurrence = data.get("recurrence") or None
    if recurrence is not None and not RECURRENCE_RE.match(str(recurrence)):
        return None, "Recurrence must look like daily or weekly:mon,wed."

    due_date = str(data.get("due_date") or "").strip() or None
    if due_date:
        try:
            due_date = parse_day(due_date).isoformat()
        except ValueError:
            return None, "Invalid due date format. Expected YYYY-MM-DD."
    elif recurrence:
        due_date = planner_nlp.next_occurrence(recurrence, _user_today_date(user_id)).isoformat()

    due_time = str(data.get("due_time") or (defaults["default_due_time"] if due_date else "")).strip() or None
    if due_time:
        try:
            due_time = datetime.strptime(due_time, "%H:%M").strftime("%H:%M")
        except ValueError:
            return None, "Invalid due time format. Expected HH:MM."

    return {
        "title": title,
        "subject": str(data.get("subject") or "").strip()[:100] or defaults["default_subject"],
        "priority": {"1": 1, "2": 2, "3": 3}.get(str(data.get("priority")), defaults["default_priority"]),
        "estimated_minutes": estimated_minutes,
        "due_date": due_date,
        "due_time": due_time,
        "notes": str(data.get("notes") or "").strip()[:MAX_NOTES_LENGTH],
        "recurrence": recurrence,
    }, None


def insert_task(conn, user_id, **columns):
    """Add a task and return its id. Columns that are left out keep the table's default."""
    columns["user_id"] = user_id
    return conn.execute(
        sql.SQL("INSERT INTO planner_tasks ({}) VALUES ({}) RETURNING id").format(
            sql.SQL(", ").join(map(sql.Identifier, columns)), sql.SQL(", ").join(map(sql.Placeholder, columns))),
        columns,
    ).fetchone()["id"]


def add_prerequisites(conn, user_id, edges):
    """``edges``: pairs of a task and the task that has to be done before it."""
    conn.cursor().executemany(
        """INSERT INTO task_dependencies (user_id, task_id, depends_on_task_id)
           VALUES (%s, %s, %s) ON CONFLICT (task_id, depends_on_task_id) DO NOTHING""",
        [(user_id, task_id, needed_id) for task_id, needed_id in edges])


def owned_task(conn, user_id, task_id):
    """This student's task, or None."""
    return conn.execute("SELECT * FROM planner_tasks WHERE id = %s AND user_id = %s AND is_deleted = 0",
                        (task_id, user_id)).fetchone()


def owned_ids(conn, user_id, task_ids):
    """Which of these tasks exist and belong to this student."""
    if not task_ids:
        return set()
    return {r["id"] for r in conn.execute(
        "SELECT id FROM planner_tasks WHERE user_id = %s AND is_deleted = 0 AND id = ANY(%s)",
        (user_id, list(task_ids)),
    ).fetchall()}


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
    """Tick (or untick) tasks and everything below them, and return the ids of those that changed. What was done before
    keeps its time."""
    completed_at = utc_text(datetime.now(timezone.utc)) if done else None
    return [r["id"] for r in conn.execute(
        """UPDATE planner_tasks
           SET completed = %s, completed_at = %s, updated_at = CURRENT_TIMESTAMP
           WHERE user_id = %s AND id = ANY(%s) AND completed IS DISTINCT FROM %s RETURNING id""",
        (int(done), completed_at, user_id, _family(conn, user_id, task_ids), int(done)),
    ).fetchall()]


def _delete(conn, user_id, task_ids):
    """Delete tasks and everything below them, and return their ids."""
    family = _family(conn, user_id, task_ids)
    conn.execute(
        "UPDATE planner_tasks SET is_deleted = 1, updated_at = CURRENT_TIMESTAMP WHERE user_id = %s AND id = ANY(%s)",
        (user_id, family),
    )
    return family


def _undo(action, task_ids, created_ids=()):
    """What /planner/undo needs to take this back: exactly the tasks that it changed. A subtask that had been ticked or
    deleted before is not among them, so it stays that way."""
    return {"action": action, "task_ids": sorted(task_ids), "created_ids": sorted(created_ids)}


def change_tasks(conn, user_id, task_ids, changes):
    """Set these columns of these tasks. The steps below them that are due at the same time, have the same priority or belong to
    the same course as their task go along with it. Returns ``{task id: {column: what it was}}`` of all that have changed."""
    before = {}
    for columns in (*TOGETHER, tuple(name for name in changes if name not in GO_ALONG)):
        new = {name: changes[name] for name in columns if name in changes}
        if not new:
            continue
        sets = [sql.SQL("{} = {}").format(sql.Identifier(name), sql.Placeholder(name)) for name in new]
        if new.get("due_date") and "due_time" not in new:               # a day without a time is over at midnight
            sets.append(sql.SQL("due_time = COALESCE(due_time, '23:59')"))
        names, along = (columns if columns in TOGETHER else tuple(new)), sql.SQL("FALSE")
        if columns in TOGETHER:
            along = sql.SQL(" AND ").join(sql.SQL("t.{0} IS NOT DISTINCT FROM f.{0}").format(sql.Identifier(name)) for name in columns)
            if columns != ("subject",):                                 # (what is done keeps its date, but not a wrong course)
                along += sql.SQL(" AND t.completed = 0")
        rows = conn.execute(
            sql.SQL("""WITH RECURSIVE f AS (
                           SELECT id, due_date, due_time, priority, subject FROM planner_tasks
                            WHERE user_id = %(user)s AND is_deleted = 0 AND id = ANY(%(ids)s)
                           UNION
                           SELECT t.id, t.due_date, t.due_time, t.priority, t.subject FROM planner_tasks t JOIN f ON t.parent_id = f.id
                            WHERE t.user_id = %(user)s AND t.is_deleted = 0 AND {along})
                       SELECT id, {names} FROM planner_tasks WHERE id IN (SELECT id FROM f) AND is_deleted = 0 FOR UPDATE""").format(
                along=along, names=sql.SQL(", ").join(map(sql.Identifier, names))),
            {"user": user_id, "ids": list(task_ids)}).fetchall()
        for row in rows:
            before.setdefault(row["id"], {}).update((name, row[name]) for name in names)
        conn.execute(sql.SQL("UPDATE planner_tasks SET {}, updated_at = CURRENT_TIMESTAMP WHERE id = ANY(%(ids)s)").format(sql.SQL(", ").join(sets)),
                     {**new, "ids": [row["id"] for row in rows]})
    return before


def undo_changes(user_id, before):
    """The same for changed columns. It is signed, so it can only put back what really was there."""
    return {"action": "edit", "before": _signed().dumps([user_id, sorted(before.items())])} if before else None


def _signed():
    return URLSafeSerializer(current_app.secret_key, salt="planner-undo")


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
    today = _user_today_date(user_id).isoformat()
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
    if request.headers.get("X-Requested-With") == "XMLHttpRequest" or request.args.get("json") == "1":
        return jsonify({"tasks": tasks})

    import planner_view  # local import: planner_view builds on this module
    return render_template("planner.html", view=planner_view.build_view(conn, user_id, tasks))


@planner_bp.route("/add", methods=["POST"])
@require_auth
def add_task(user_id):
    payload = json_body()
    validated, error = validate_task_input(payload, user_id=user_id)
    if error:
        return api_error(error, "VALIDATION_ERROR", 400)

    conn = get_db()
    task_id = insert_task(conn, user_id, **validated)
    milestones.reach(conn, user_id, "first_task")
    conn.commit()

    _check_achievements_safely(user_id)
    return jsonify({"success": True, "task": _task_response(conn, task_id, user_id)}), 201


@planner_bp.route("/update/<int:task_id>", methods=["POST"])
@require_auth
def update_task(user_id, task_id):
    payload = json_body()
    conn = get_db()

    row = owned_task(conn, user_id, task_id)
    if row is None:
        return api_error("Task not found.", "TASK_NOT_FOUND", 404)

    # What isn't sent stays as it is: another tab or the phone may have changed it in the meantime.
    sent = {name for name in EDITABLE if name in payload}
    if sent & {"due_date", "recurrence"}:                   # (these may bring a time or a date with them)
        sent |= {"due_date", "due_time"}
    kept = {name: row[name] for name in EDITABLE if row[name] and (name in sent or name not in ("due_date", "due_time"))}
    validated, error = validate_task_input({**kept, **payload}, user_id=user_id)
    if error:
        return api_error(error, "VALIDATION_ERROR", 400)
    changes = {name: validated[name] for name in EDITABLE if name in sent and validated[name] != row[name]}
    before = change_tasks(conn, user_id, [task_id], changes)
    conn.commit()
    if changes and not before:         # deleted in another tab since we looked
        return api_error("Task not found.", "TASK_NOT_FOUND", 404)
    return jsonify({"success": True, "task": _task_response(conn, task_id, user_id), "undo": undo_changes(user_id, before)})


@planner_bp.route("/toggle/<int:task_id>", methods=["POST"])
@require_auth
def toggle_task(user_id, task_id):
    conn = get_db()
    row = owned_task(conn, user_id, task_id)
    if row is None:
        return api_error("Task not found.", "TASK_NOT_FOUND", 404)

    # A script says what it wants, so that a page that is out of date doesn't reopen what another tab has just finished.
    wanted = json_body().get("completed")
    done = not row["completed"] if wanted is None else truthy(wanted)
    changed = set_completed(conn, user_id, [task_id], done)
    undo = _undo("complete", changed, _spawn_next_occurrence(conn, user_id, row)) if done and not row["completed"] else None

    conn.commit()
    _check_achievements_safely(user_id)

    if wants_json():
        return jsonify({"success": True, "task": _task_response(conn, task_id, user_id), "undo": undo})

    return redirect(request.referrer or "/dashboard")


def _spawn_next_occurrence(conn, user_id, row):
    """Completing a recurring top-level task ("every mon/wed") creates its next occurrence once, with the same steps, to be
    done again. Returns the ids of the new tasks."""
    recurrence = row["recurrence"]
    if not recurrence or row["parent_id"] is not None:
        return []
    today = _user_today_date(user_id)
    try:
        base = parse_day(str(row["due_date"])[:10])
    except ValueError:                      # none, or one saved before dates were checked
        base = today
    next_date = planner_nlp.next_occurrence(recurrence, max(base, today) + timedelta(days=1))
    exists = conn.execute(
        """SELECT 1 FROM planner_tasks WHERE user_id = %s AND title = %s AND recurrence = %s AND due_date = %s
              AND is_deleted = 0 AND completed = 0 AND parent_id IS NULL""",
        (user_id, row["title"], recurrence, next_date.isoformat()),
    ).fetchone()
    if exists:
        return []

    def later(due_date):
        try:
            return (parse_day(str(due_date)[:10]) + (next_date - base)).isoformat()
        except ValueError:
            return None
    new = {row["id"]: insert_task(
        conn, user_id, title=row["title"], subject=row["subject"], due_date=next_date.isoformat(),
        due_time=row["due_time"] or "23:59", estimated_minutes=row["estimated_minutes"], priority=row["priority"],
        notes=row["notes"] or "", recurrence=recurrence, sort_order=row["sort_order"])}
    steps = conn.execute("SELECT * FROM planner_tasks WHERE id = ANY(%s) AND id <> %s ORDER BY id",
                         (_family(conn, user_id, [row["id"]]), row["id"])).fetchall()
    for step in steps:                      # (a step is always younger than what it belongs to)
        new[step["id"]] = insert_task(
            conn, user_id, parent_id=new[step["parent_id"]], title=step["title"], subject=step["subject"], due_date=later(step["due_date"]),
            due_time=step["due_time"], estimated_minutes=step["estimated_minutes"], priority=step["priority"], notes=step["notes"] or "",
            sort_order=step["sort_order"])
    add_prerequisites(conn, user_id, [(new[edge["task_id"]], new[edge["depends_on_task_id"]]) for edge in conn.execute(
        "SELECT task_id, depends_on_task_id FROM task_dependencies WHERE user_id = %s AND task_id = ANY(%s) AND depends_on_task_id = ANY(%s)",
        (user_id, list(new), list(new))).fetchall()])
    return list(new.values())


@planner_bp.route("/delete/<int:task_id>", methods=["POST", "DELETE"])
@require_auth
def delete_task(user_id, task_id):
    conn = get_db()
    row = owned_task(conn, user_id, task_id)
    if row is None:
        return api_error("Task not found.", "TASK_NOT_FOUND", 404)

    undo = _undo("delete", _delete(conn, user_id, [task_id]))
    conn.commit()
    return jsonify({"success": True, "message": "Task deleted successfully.", "undo": undo})


def archived_tasks(conn, user_id):
    """What the Weekly Reset put away, latest first. Steps are only listed if their task is still there."""
    return conn.execute(
        """SELECT t.id, t.title, t.subject, t.due_date, t.archived_at FROM planner_tasks t
             LEFT JOIN planner_tasks p ON p.id = t.parent_id
            WHERE t.user_id = %s AND t.archived_at IS NOT NULL AND (p.id IS NULL OR p.archived_at IS DISTINCT FROM t.archived_at)
            ORDER BY t.archived_at DESC, t.id""", (user_id,)).fetchall()


@planner_bp.route("/restore/<int:task_id>", methods=["POST"])
@require_auth
def restore_archived(user_id, task_id):
    """Bring an archived task back, with the steps that were archived together with it."""
    conn = get_db()
    restored = conn.execute(
        """WITH RECURSIVE family AS (
               SELECT id, archived_at FROM planner_tasks WHERE user_id = %s AND id = %s AND archived_at IS NOT NULL
               UNION
               SELECT t.id, t.archived_at FROM planner_tasks t JOIN family f ON t.parent_id = f.id AND t.archived_at = f.archived_at)
           UPDATE planner_tasks SET is_deleted = 0, archived_at = NULL, updated_at = CURRENT_TIMESTAMP
            WHERE id IN (SELECT id FROM family)""", (user_id, task_id)).rowcount
    if not restored:
        return api_error("Task not found.", "TASK_NOT_FOUND", 404)
    conn.commit()
    return jsonify({"success": True, "restored": restored})


@planner_bp.route("/undo", methods=["POST"])
@require_auth
def undo_action(user_id):
    """Take back a delete, a tick or a change. The body is the ``undo`` that the action was answered with (see _undo)."""
    payload = json_body()
    action = payload.get("action")
    if action == "edit":
        return _undo_edit(user_id, payload.get("before"))
    lists = [payload.get("task_ids"), payload.get("created_ids") or []]
    if action not in ("complete", "delete") or not all(
            isinstance(ids, list) and len(ids) <= MAX_UNDO_TASKS and None not in map(whole_number, ids) for ids in lists) or not lists[0]:
        return api_error("There is nothing to undo.", "INVALID_UNDO", 400)
    task_ids, created_ids = ([whole_number(i) for i in ids] for ids in lists)

    conn = get_db()
    known = conn.execute("SELECT COUNT(*) AS n FROM planner_tasks WHERE user_id = %s AND id = ANY(%s)",
                         (user_id, task_ids)).fetchone()["n"]
    if known != len(set(task_ids)):
        return api_error("This can’t be undone any more: the task is gone for good.", "TASK_NOT_FOUND", 404)
    if action == "delete":
        restored = conn.execute(
            """UPDATE planner_tasks SET is_deleted = 0, archived_at = NULL, updated_at = CURRENT_TIMESTAMP
                WHERE user_id = %s AND id = ANY(%s) AND is_deleted = 1""", (user_id, task_ids)).rowcount
    else:
        restored = conn.execute(
            """UPDATE planner_tasks SET completed = 0, completed_at = NULL, updated_at = CURRENT_TIMESTAMP
                WHERE user_id = %s AND id = ANY(%s) AND completed = 1 AND is_deleted = 0""", (user_id, task_ids)).rowcount
        conn.execute(       # the next occurrence of a repeating task, unless that is done already as well
            """UPDATE planner_tasks SET is_deleted = 1, updated_at = CURRENT_TIMESTAMP
                WHERE user_id = %s AND id = ANY(%s) AND completed = 0""", (user_id, created_ids))
    conn.commit()
    return jsonify({"success": True, "restored": restored})


def _undo_edit(user_id, before):
    try:
        whose, tasks = _signed().loads(before)
    except (BadData, TypeError, ValueError):
        whose = None
    if whose != user_id:
        return api_error("There is nothing to undo.", "INVALID_UNDO", 400)
    conn, restored = get_db(), 0
    for task_id, columns in tasks:
        restored += conn.execute(
            sql.SQL("UPDATE planner_tasks SET {}, updated_at = CURRENT_TIMESTAMP WHERE id = {} AND user_id = {} AND is_deleted = 0").format(
                sql.SQL(", ").join(sql.SQL("{} = {}").format(sql.Identifier(name), sql.Placeholder(name)) for name in columns),
                sql.Placeholder("task"), sql.Placeholder("user")),
            {**columns, "task": task_id, "user": user_id}).rowcount
    if not restored:
        return api_error("This can’t be undone any more: the task is gone.", "TASK_NOT_FOUND", 404)
    conn.commit()
    return jsonify({"success": True, "restored": restored})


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
    payload = json_body()
    parent_id = whole_number(payload.get("parent_id"))
    if parent_id is None:
        return api_error("A valid parent task ID is required.", "INVALID_PARENT_ID", 400)

    title = " ".join(str(payload.get("title") or "").split())
    if not title:
        return api_error("Subtask title is required.", "TITLE_REQUIRED", 400)
    if len(title) > MAX_TITLE_LENGTH:
        return api_error(f"Subtask title exceeds maximum length of {MAX_TITLE_LENGTH} characters.", "TITLE_TOO_LONG", 400)

    conn = get_db()
    parent = owned_task(conn, user_id, parent_id)
    if parent is None:
        return api_error("Parent task not found.", "PARENT_TASK_NOT_FOUND", 404)
    if _level(conn, user_id, parent_id) >= MAX_SUBTASK_LEVELS:
        return api_error(f"Subtasks can be nested {MAX_SUBTASK_LEVELS} levels deep.", "TOO_DEEP", 400)

    task_id = insert_task(conn, user_id, parent_id=parent_id, title=title, estimated_minutes=15, **{name: parent[name] for name in GO_ALONG})
    conn.commit()
    return jsonify({"success": True, "task": _task_response(conn, task_id, user_id)}), 201


@planner_bp.route("/batch", methods=["POST"])
@require_auth
def batch_tasks(user_id):
    payload = json_body()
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
    owned_rows = conn.execute(
        "SELECT * FROM planner_tasks WHERE user_id = %s AND is_deleted = 0 AND id = ANY(%s)",
        (user_id, task_ids),
    ).fetchall()

    if len(owned_rows) != len(task_ids):
        return api_error("One or more tasks were not found.", "TASK_NOT_FOUND", 404)

    undo = None
    if action == "complete":
        changed = set_completed(conn, user_id, task_ids)
        undo = _undo(action, changed, chain(*(_spawn_next_occurrence(conn, user_id, row) for row in owned_rows if not row["completed"])))
    elif action == "delete":
        undo = _undo(action, _delete(conn, user_id, task_ids))
    else:       # shift_today
        undo = undo_changes(user_id, change_tasks(conn, user_id, task_ids, {"due_date": _user_today_date(user_id).isoformat()}))

    conn.commit()
    _check_achievements_safely(user_id)
    return jsonify({"success": True, "action": action, "updated": len(task_ids), "undo": undo})

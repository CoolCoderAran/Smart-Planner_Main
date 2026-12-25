"""Take the tasks along.

    GET /planner/export?format=csv     one table with one header row, for Excel, Sheets, Notion and the like
    GET /planner/export?format=json    the same rows, with numbers and lists as such

Settings → Your data has everything else as well. Deadlines for other calendars: deadline_events, in /calendar/export.ics.
"""
import csv
import io
import json
from datetime import datetime, timedelta, timezone

from flask import Blueprint, Response, request

import db
import planner
import scheduling_data
from api import api_error
from auth import require_auth
from settings_store import _csv_safe
from timezones import plausible, to_local, user_zone

task_export_bp = Blueprint("task_export", __name__, url_prefix="/planner")

# (status: open, done or archived)
COLUMNS = ("title", "course", "priority", "due_date", "due_time", "estimated_minutes", "status", "completed_at",
           "part_of", "waits_for", "repeats", "notes", "created_at", "id", "part_of_id")
DEADLINE_MINUTES = 15           # how long a deadline is in a calendar: it ends when the task is due


def task_rows(conn, user_id):
    """Every task as COLUMNS, each one followed by its subtasks, the archived ones last. Times are on the student's own clock."""
    tz = user_zone(conn, user_id)

    def clock_time(value):
        moment = to_local(value, tz) if value else None
        return moment.strftime("%Y-%m-%d %H:%M") if moment else None

    tasks, waiting = [], planner.load_index_tasks(conn, user_id)[::-1]
    while waiting:
        task = waiting.pop()
        tasks.append(task)
        waiting.extend(task["subtasks"][::-1])
    tasks += conn.execute("SELECT * FROM planner_tasks WHERE user_id = %s AND archived_at IS NOT NULL ORDER BY id", (user_id,)).fetchall()
    titles = {t["id"]: t["title"] for t in tasks}
    needs = {}
    for task_id, needed in sorted(scheduling_data.dependency_edges(conn, user_id)):
        if needed in titles:
            needs.setdefault(task_id, []).append(titles[needed])
    return [{
        "title": t["title"], "course": t["subject"], "priority": t["priority"], "due_date": t["due_date"], "due_time": t["due_time"],
        "estimated_minutes": t["estimated_minutes"], "status": "archived" if t["archived_at"] else "done" if t["completed"] else "open",
        "completed_at": clock_time(t["completed_at"]), "part_of": titles.get(t["parent_id"]), "waits_for": needs.get(t["id"], []),
        "repeats": t["recurrence"], "notes": t["notes"], "created_at": clock_time(t["created_at"]), "id": t["id"],
        "part_of_id": t["parent_id"],
    } for t in tasks]


@task_export_bp.route("/export", methods=["GET"])
@require_auth
def export_tasks(user_id):
    kind = request.args.get("format", "csv").lower()
    if kind not in ("csv", "json"):
        return api_error("Choose csv or json.", "INVALID_FORMAT", 400)
    conn = db.get_db()
    rows, tz = task_rows(conn, user_id), user_zone(conn, user_id)
    now = datetime.now(tz)
    if kind == "json":
        body = json.dumps({"exported_at": now.isoformat(timespec="seconds"), "timezone": str(tz), "tasks": rows}, indent=2, ensure_ascii=False)
    else:
        table = io.StringIO()
        writer = csv.writer(table)
        writer.writerow(COLUMNS)
        writer.writerows([_csv_safe("; ".join(v) if isinstance(v, list) else v) for v in row.values()] for row in rows)
        body = "\ufeff" + table.getvalue()          # the mark tells Excel that this is UTF-8
    return Response(body, content_type=f"{'application/json' if kind == 'json' else 'text/csv'}; charset=utf-8", headers={
        "Content-Disposition": f"attachment; filename=syllabix-tasks-{now:%Y%m%d}.{kind}", "Cache-Control": "private, no-store"})


def deadline_events(conn, user_id):
    """What is still to be done, as rows for calendar_providers.ics.build_ics. It never makes the student look busy."""
    tz = user_zone(conn, user_id)
    events = []
    for t in conn.execute(
            """SELECT id, title, subject, priority, due_date, due_time, estimated_minutes, notes, updated_at FROM planner_tasks
                WHERE user_id = %s AND is_deleted = 0 AND completed = 0 AND NOT is_sample AND due_date IS NOT NULL
                ORDER BY due_date, id""", (user_id,)).fetchall():
        due = scheduling_data.task_deadline(t["due_date"], t["due_time"], tz)
        if due is None or not plausible(due):
            continue
        all_day = (due.hour, due.minute) == (23, 59)            # any time that day
        day = due.date().isoformat()
        facts = [f"P{t['priority'] or 2}", f"about {t['estimated_minutes']} min" if t["estimated_minutes"] else ""]
        events.append({
            "uid": f"sp-task-{t['id']}@smartplanner", "title": f"Due: {t['title']}", "category": t["subject"], "is_all_day": all_day,
            "start_time": day if all_day else (due - timedelta(minutes=DEADLINE_MINUTES)).astimezone(timezone.utc),
            "end_time": day if all_day else due.astimezone(timezone.utc),
            "description": "\n".join(filter(None, [" · ".join(filter(None, facts)), t["notes"]])),
            "updated_at": t["updated_at"], "transparent": True,
        })
    return events

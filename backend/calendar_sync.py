import os
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlencode

import requests
from flask import Blueprint, render_template, request, jsonify, redirect, url_for, session, current_app
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from auth import require_auth
from validator import validate_schedule
import calendar_engine
from revisions import RevisionRecorder
import db
from timezones import plausible


calendar_bp = Blueprint("calendar", __name__, url_prefix="/api/calendar")
MAX_DESCRIPTION_LENGTH = 5000


def api_error(message, code, status):
    return jsonify({
        "error": message,
        "code": code,
    }), status


def _user_timezone(conn, user_id):
    row = conn.execute(
        "SELECT timezone FROM users WHERE id = %s",
        (user_id,),
    ).fetchone()

    try:
        return ZoneInfo(
            row["timezone"]
            if row and row["timezone"]
            else "UTC"
        )
    except ZoneInfoNotFoundError:
        return timezone.utc


def _format_utc(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _feed_time(value, is_all_day):
    """Return a timed event boundary as ISO-8601 UTC ('...Z')."""
    if is_all_day or not value or len(str(value)) == 10:
        return value

    try:
        parsed = datetime.fromisoformat(
            str(value).replace("Z", "+00:00").replace(" ", "T")
        )
    except ValueError:
        return value

    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)

    return parsed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _request_boundary(value):
    try:
        parsed = datetime.fromisoformat(
            str(value).replace("Z", "+00:00")
        )

        if parsed.tzinfo is None:
            return str(value)[:19].replace("T", " ")

        return _format_utc(parsed)

    except (TypeError, ValueError, OverflowError):
        return str(value)[:19].replace("T", " ")


def validate_event_input(data, *, user_tz=timezone.utc):
    title = str(data.get("title", "")).strip()

    if not title:
        return None, "Event title cannot be empty."

    if len(title) > 255:
        return None, "Event title exceeds 255 characters."

    description = str(data.get("description") or "").strip()[:MAX_DESCRIPTION_LENGTH]
    location = str(data.get("location") or "").strip()[:255]
    category = str(data.get("category") or "General").strip()[:100] or "General"

    is_all_day = (
        1
        if data.get("is_all_day") in [True, 1, "1", "true"]
        else 0
    )

    start_raw = str(data.get("start_time", "")).strip()
    end_raw = str(data.get("end_time", "")).strip()

    try:
        if is_all_day:
            start_dt = datetime.strptime(
                start_raw.split("T")[0],
                "%Y-%m-%d",
            )

            end_source = (
                end_raw.split("T")[0]
                if end_raw
                else start_raw.split("T")[0]
            )

            end_dt = datetime.strptime(
                end_source,
                "%Y-%m-%d",
            )

            if end_dt <= start_dt:
                end_dt = start_dt + timedelta(days=1)

        else:
            start_dt = datetime.strptime(
                start_raw,
                "%Y-%m-%dT%H:%M",
            ).replace(tzinfo=user_tz)

            end_dt = datetime.strptime(
                end_raw,
                "%Y-%m-%dT%H:%M",
            ).replace(tzinfo=user_tz)

            if end_dt <= start_dt:
                return None, "End time must be after start time."

        if not (plausible(start_dt) and plausible(end_dt)):
            return None, "Check the year: events must lie between 1900 and 2199."

    except (TypeError, ValueError):
        return None, (
            "Invalid date/time format. "
            "Expected ISO YYYY-MM-DDTHH:MM."
        )

    if is_all_day:
        start_out = start_dt.strftime("%Y-%m-%d")
        end_out = end_dt.strftime("%Y-%m-%d")
    else:
        start_out = _format_utc(start_dt)
        end_out = _format_utc(end_dt)

    return {
        "title": title,
        "description": description,
        "location": location,
        "category": category,
        "is_all_day": is_all_day,
        "start_time": start_out,
        "end_time": end_out,
    }, None


# ---------------------------------------------------------------------------
# Calendar page + feed
# ---------------------------------------------------------------------------

@calendar_bp.route("/calendar", methods=["GET"])
@require_auth
def calendar_view(user_id):
    # The real calendar page (with task data) lives at /calendar.
    return redirect(url_for("calendar_page", **request.args))


@calendar_bp.route("/feed", methods=["GET"])
@require_auth
def get_feed(user_id):
    start_str = request.args.get("start")
    end_str = request.args.get("end")

    if not start_str or not end_str:
        return api_error(
            "Query parameters 'start' and 'end' are required",
            "MISSING_RANGE",
            400,
        )

    start_bound = _request_boundary(start_str)
    end_bound = _request_boundary(end_str)

    conn = db.get_db()
    cursor = conn.cursor()
    user_tz = _user_timezone(conn, user_id)

    cursor.execute(
        """
        SELECT
            e.id,
            e.title,
            e.description,
            e.location,
            e.category,
            e.start_time,
            e.end_time,
            e.is_all_day,
            e.planner_task_id,
            e.google_event_id,
            e.provider,
            e.connection_id,
            e.sync_status,
            e.conflict_note,
            e.sync_error,
            e.is_sample,
            (c.id IS NOT NULL AND (c.provider = 'ics' OR NOT c.can_write)) AS read_only,
            'event' AS entity_type
        FROM events e
        LEFT JOIN calendar_connections c ON c.id = e.connection_id
        WHERE e.user_id = %s
          AND e.is_deleted = 0
          AND e.start_time < %s
          AND e.end_time > %s
        """,
        (user_id, end_bound, start_bound),
    )

    events = [dict(row) for row in cursor.fetchall()]

    for event in events:
        event["start_time"] = _feed_time(
            event["start_time"],
            event["is_all_day"],
        )
        event["end_time"] = _feed_time(
            event["end_time"],
            event["is_all_day"],
        )

    linked_task_ids = {
        row["planner_task_id"]
        for row in events
        if row["planner_task_id"]
    }

    cursor.execute(
        """
        SELECT
            id,
            title,
            subject AS category,
            due_date,
            due_time,
            estimated_minutes,
            priority,
            completed,
            'task' AS entity_type
        FROM planner_tasks
        WHERE user_id = %s
          AND is_deleted = 0
          AND due_date IS NOT NULL
        """,
        (user_id,),
    )

    raw_tasks = cursor.fetchall()
    projected_tasks = []

    for task in raw_tasks:
        if task["id"] in linked_task_ids:
            continue

        due_date = task["due_date"]
        due_time = task["due_time"] or "23:59"

        # Task due dates/times are stored in the user's local time; convert
        # them to UTC so they compare correctly with the UTC range bounds.
        try:
            start_local = datetime.strptime(
                f"{due_date} {due_time}",
                "%Y-%m-%d %H:%M",
            ).replace(tzinfo=user_tz)
            end_local = start_local + timedelta(
                minutes=task["estimated_minutes"] or 30
            )
            start_iso = _format_utc(start_local)
            end_iso = _format_utc(end_local)
        except (ValueError, OverflowError):
            continue

        if not (
            start_iso < end_bound
            and end_iso > start_bound
        ):
            continue

        projected_tasks.append({
            "id": task["id"],
            "title": task["title"],
            "description": (
                f"Priority: {task['priority']} | "
                f"Status: "
                f"{'Completed' if task['completed'] else 'Pending'}"
            ),
            "location": "",
            "category": task["category"] or "Task",
            "start_time": start_iso.replace(" ", "T") + "Z",
            "end_time": end_iso.replace(" ", "T") + "Z",
            "is_all_day": 0,
            "completed": task["completed"],
            "priority": task["priority"],
            "estimated_minutes": task["estimated_minutes"],
            "subject": task["category"] if task["category"] != "Task" else "",
            "due_date": due_date,
            "due_time": task["due_time"],
            "entity_type": "task",
        })

    combined_feed = events + projected_tasks

    return jsonify({
        "feed": combined_feed,
    }), 200


# ---------------------------------------------------------------------------
# CRUD for Calendar Events
# ---------------------------------------------------------------------------

@calendar_bp.route("/events/add", methods=["POST"])
@require_auth
def add_calendar_event(user_id):
    payload = (
        request.get_json(silent=True)
        or request.form.to_dict()
    )

    conn = db.get_db()

    data, error = validate_event_input(
        payload,
        user_tz=_user_timezone(conn, user_id),
    )

    if error:
        return api_error(
            error,
            "VALIDATION_ERROR",
            400,
        )

    planner_task_id = (
        payload.get("task_id")
        or payload.get("planner_task_id")
    )

    if planner_task_id in ("", None):
        planner_task_id = None

    else:
        try:
            planner_task_id = int(planner_task_id)
        except (TypeError, ValueError):
            return api_error(
                "Invalid task_id.",
                "VALIDATION_ERROR",
                400,
            )

        owned = conn.execute(
            """
            SELECT id
            FROM planner_tasks
            WHERE id = %s
              AND user_id = %s
              AND is_deleted = 0
            """,
            (planner_task_id, user_id),
        ).fetchone()

        if not owned:
            return api_error(
                "Task not found or permission denied.",
                "TASK_NOT_FOUND",
                404,
            )

    username_row = conn.execute(
        "SELECT username FROM users WHERE id = %s",
        (user_id,),
    ).fetchone()

    username = (
        username_row["username"]
        if username_row
        else None
    )

    cursor = conn.cursor()

    cursor.execute(
        """
        INSERT INTO events (
            user_id,
            username,
            planner_task_id,
            title,
            description,
            location,
            category,
            start_time,
            end_time,
            is_all_day,
            source
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'calendar')
RETURNING id""",
        (
            user_id,
            username,
            planner_task_id,
            data["title"],
            data["description"],
            data["location"],
            data["category"],
            data["start_time"],
            data["end_time"],
            data["is_all_day"],
        ),
    )

    event_id = cursor.fetchone()["id"]

    # Outbound sync: mark for push in the SAME transaction, push after commit (non-blocking).
    queued = calendar_engine.after_local_change(conn, user_id, event_id, "create")
    conn.commit()
    if queued:
        calendar_engine.schedule_push(user_id)

    return jsonify({
        "message": "Event created",
        "event_id": event_id,
    }), 201


@calendar_bp.route("/events/update/<int:event_id>", methods=["POST"])
@require_auth
def update_calendar_event(user_id, event_id):
    payload = (
        request.get_json(silent=True)
        or request.form.to_dict()
    )

    conn = db.get_db()

    data, error = validate_event_input(
        payload,
        user_tz=_user_timezone(conn, user_id),
    )

    if error:
        return api_error(
            error,
            "VALIDATION_ERROR",
            400,
        )

    cursor = conn.cursor()

    cursor.execute(
        """
        SELECT e.id, (c.id IS NOT NULL AND (c.provider = 'ics' OR NOT c.can_write)) AS read_only
        FROM events e
        LEFT JOIN calendar_connections c ON c.id = e.connection_id
        WHERE e.id = %s
          AND e.user_id = %s
          AND e.is_deleted = 0
        """,
        (event_id, user_id),
    )

    existing = cursor.fetchone()
    if not existing:
        return api_error(
            "Event not found.",
            "EVENT_NOT_FOUND",
            404,
        )
    if existing["read_only"]:
        return api_error(
            "This event comes from a read-only calendar, so it can't be edited here. "
            "You can hide it by deleting it.",
            "EVENT_READ_ONLY",
            403,
        )

    cursor.execute(
        """
        UPDATE events
        SET
            title = %s,
            description = %s,
            location = %s,
            category = %s,
            start_time = %s,
            end_time = %s,
            is_all_day = %s,
            updated_at = CURRENT_TIMESTAMP
        WHERE id = %s
          AND user_id = %s
        """,
        (
            data["title"],
            data["description"],
            data["location"],
            data["category"],
            data["start_time"],
            data["end_time"],
            data["is_all_day"],
            event_id,
            user_id,
        ),
    )

    queued = calendar_engine.after_local_change(conn, user_id, event_id, "update")
    conn.commit()
    if queued:
        calendar_engine.schedule_push(user_id)

    return jsonify({
        "message": "Event updated successfully",
    }), 200


@calendar_bp.route(
    "/events/delete/<int:event_id>",
    methods=["DELETE", "POST"],
)
@require_auth
def delete_calendar_event(user_id, event_id):
    conn = db.get_db()

    cursor = conn.cursor()

    cursor.execute(
        """
        UPDATE events
        SET
            is_deleted = 1,
            updated_at = CURRENT_TIMESTAMP
        WHERE id = %s
          AND user_id = %s
          AND is_deleted = 0
        """,
        (event_id, user_id),
    )

    if cursor.rowcount == 0:
        return api_error(
            "Event not found or permission denied.",
            "EVENT_NOT_FOUND",
            404,
        )

    queued = calendar_engine.after_local_change(conn, user_id, event_id, "delete")
    conn.commit()
    if queued:
        calendar_engine.schedule_push(user_id)

    return jsonify({
        "message": "Event deleted successfully",
    }), 200


@calendar_bp.route("/apply-schedule", methods=["POST"])
@require_auth
def apply_schedule(user_id):
    payload = request.get_json(silent=True) or {}
    blocks = payload.get("blocks")

    valid, sanitized, error = validate_schedule(blocks)

    if not valid:
        return api_error(
            error,
            "VALIDATION_ERROR",
            400,
        )

    if not sanitized:
        return api_error(
            "No schedule blocks to apply.",
            "EMPTY_SCHEDULE",
            400,
        )

    conn = db.get_db()

    user_tz = _user_timezone(conn, user_id)

    username_row = conn.execute(
        "SELECT username FROM users WHERE id = %s",
        (user_id,),
    ).fetchone()

    username = (
        username_row["username"]
        if username_row
        else None
    )

    created_ids = []
    db.lock_user_schedule(conn, user_id)
    recorder = RevisionRecorder(conn, user_id, "chat_apply", f"Syllabix AI added {len(sanitized)} study block(s)")

    for block in sanitized:
        task_id = block.get("task_id")

        if task_id is not None:
            try:
                task_id = int(task_id)
            except (TypeError, ValueError):
                task_id = None
            else:
                owned = conn.execute(
                    """
                    SELECT id
                    FROM planner_tasks
                    WHERE id = %s
                      AND user_id = %s
                      AND is_deleted = 0
                    """,
                    (task_id, user_id),
                ).fetchone()

                if not owned:
                    task_id = None

        start_dt = datetime.strptime(
            f"{block['date']} {block['start_time']}",
            "%Y-%m-%d %H:%M",
        ).replace(tzinfo=user_tz)

        end_dt = datetime.strptime(
            f"{block['date']} {block['end_time']}",
            "%Y-%m-%d %H:%M",
        ).replace(tzinfo=user_tz)

        if end_dt <= start_dt:
            return api_error(
                "Schedule block end time must be after start time.",
                "INVALID_BLOCK_TIME",
                400,
            )

        start_time = _format_utc(start_dt)
        end_time = _format_utc(end_dt)

        cursor = conn.execute(
            """
            INSERT INTO events (
                user_id,
                username,
                planner_task_id,
                title,
                description,
                location,
                category,
                start_time,
                end_time,
                is_all_day,
                source
            )
            VALUES (%s, %s, %s, %s, '', '', 'AI Schedule', %s, %s, 0, 'ai')
RETURNING id""",
            (
                user_id,
                username,
                task_id,
                block["title"],
                start_time,
                end_time,
            ),
        )

        created_ids.append(cursor.fetchone()["id"])

    queued_any = False
    for new_id in created_ids:
        recorder.created("event", new_id)
        queued_any = calendar_engine.after_local_change(conn, user_id, new_id, "create") or queued_any
    revision_id = recorder.finish()
    conn.commit()
    if queued_any:
        calendar_engine.schedule_push(user_id)

    return jsonify({
        "message": (
            f"Applied {len(created_ids)} "
            "schedule block(s) to your Calendar."
        ),
        "event_ids": created_ids,
        "revision_id": revision_id,
    }), 201



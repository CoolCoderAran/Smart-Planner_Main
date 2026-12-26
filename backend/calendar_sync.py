from datetime import datetime, time, timedelta, timezone

from flask import Blueprint, jsonify, request

from api import api_error, json_body, sent_fields, truthy, whole_number
from auth import require_auth
from validator import validate_schedule
import calendar_engine
import planner
import trust
from revisions import RevisionRecorder, revive_events
import db
from scheduling_data import STUDY_BLOCK_SOURCES, task_deadline
from timezones import count, parse_utc, plausible, user_zone, utc_iso, utc_text


calendar_bp = Blueprint("calendar", __name__, url_prefix="/api/calendar")
MAX_DESCRIPTION_LENGTH = 5000
CLOCKS_CHANGE = "End time must be after start time: the clocks are set forward in between."


DEADLINE_MARK = timedelta(minutes=30)       # how tall a deadline is among the hours of a day: it ends when the task is due


def _deadline_mark(due):
    """Where the calendar shows that a task is due: ``(start, end, is_all_day)`` in the student's time. Any time that day (11:59 PM,
    which is also what no time means) is a line at the top of the day, like in the .ics export. A time of its own is a mark that ends
    then. Neither is ever on another day than the one the task is due on."""
    midnight = datetime.combine(due.date(), time.min, tzinfo=due.tzinfo)
    if (due.hour, due.minute) == (23, 59):
        return midnight, midnight + timedelta(days=1), True
    if due == midnight:
        return due, due + DEADLINE_MARK, False
    return max(midnight, due - DEADLINE_MARK), due, False


def _feed_time(value, is_all_day):
    """Return a timed event boundary as ISO-8601 UTC ('...Z')."""
    return value if is_all_day or len(value) == 10 else utc_iso(value) or value


def _request_boundary(value):
    try:
        moment = datetime.fromisoformat(value)
        if moment.tzinfo:
            return utc_text(moment)
    except (ValueError, OverflowError):
        pass
    return value[:19].replace("T", " ")


def validate_event_input(data, *, user_tz=timezone.utc):
    title = str(data.get("title", "")).strip()

    if not title:
        return None, "Event title cannot be empty."

    if len(title) > 255:
        return None, "Event title exceeds 255 characters."

    description = str(data.get("description") or "").strip()[:MAX_DESCRIPTION_LENGTH]
    location = str(data.get("location") or "").strip()[:255]
    category = str(data.get("category") or "General").strip()[:100] or "General"

    is_all_day = int(truthy(data.get("is_all_day")))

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

        if not is_all_day and utc_text(end_dt) <= utc_text(start_dt):       # 2:30 to 3:15 AM, but 3 AM comes right after 2 AM
            return None, CLOCKS_CHANGE

    except (TypeError, ValueError):
        return None, (
            "Invalid date/time format. "
            "Expected ISO YYYY-MM-DDTHH:MM."
        )

    if is_all_day:
        start_out = start_dt.strftime("%Y-%m-%d")
        end_out = end_dt.strftime("%Y-%m-%d")
    else:
        start_out = utc_text(start_dt)
        end_out = utc_text(end_dt)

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
    user_tz = user_zone(conn, user_id)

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
            CASE WHEN e.connection_id IS NULL THEN 'local' ELSE e.provider END AS provider,
            e.connection_id,
            e.sync_status,
            e.conflict_note,
            e.sync_error,
            e.is_sample,
            e.source = ANY(%s) AS is_study_block,
            e.source = 'google' AS from_google,
            (c.id IS NOT NULL AND (c.provider = 'ics' OR NOT c.can_write)) AS read_only,
            'event' AS entity_type
        FROM events e
        LEFT JOIN calendar_connections c ON c.id = e.connection_id
        WHERE e.user_id = %s
          AND e.is_deleted = 0
          AND e.start_time < %s
          AND e.end_time > %s
        """,
        (list(STUDY_BLOCK_SOURCES), user_id, end_bound, start_bound),
    )

    events = [dict(row) for row in cursor.fetchall()]
    whys = trust.for_blocks(conn, user_id, user_tz, datetime.now(timezone.utc), [
        (event["id"], event["planner_task_id"], parse_utc(event["start_time"]), parse_utc(event["end_time"]))
        for event in events if event.pop("is_study_block") and not event["is_all_day"]])

    for event in events:
        event["why"] = whys.get(event["id"])
        event["start_time"] = _feed_time(
            event["start_time"],
            event["is_all_day"],
        )
        event["end_time"] = _feed_time(
            event["end_time"],
            event["is_all_day"],
        )

    # Until migration 0012 every event from Google was a task as well. Those that are left are on the calendar as the event.
    mirrored_task_ids = {event["planner_task_id"] for event in events if event.pop("from_google")}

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
            completed
        FROM planner_tasks
        WHERE user_id = %s
          AND is_deleted = 0
          AND due_date IS NOT NULL
        """,
        (user_id,),
    )

    raw_tasks = cursor.fetchall()
    projected_tasks = []
    since, till = (bound + " 00:00:00" if len(bound) == 10 else bound for bound in (start_bound, end_bound))

    for task in raw_tasks:
        due = task_deadline(task["due_date"], task["due_time"], user_tz)
        if task["id"] in mirrored_task_ids or due is None or not plausible(due):
            continue
        start, end, any_time = _deadline_mark(due)
        if not (utc_text(start) < till and utc_text(end) > since):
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
            "start_time": start.date().isoformat() if any_time else utc_iso(start),
            "end_time": end.date().isoformat() if any_time else utc_iso(end),
            "is_all_day": int(any_time),
            "completed": task["completed"],
            "priority": task["priority"],
            "estimated_minutes": task["estimated_minutes"],
            "subject": task["category"] if task["category"] != "Task" else "",
            "due_date": task["due_date"],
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
    payload = sent_fields()

    conn = db.get_db()

    data, error = validate_event_input(
        payload,
        user_tz=user_zone(conn, user_id),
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
        planner_task_id = whole_number(planner_task_id)
        if planner_task_id is None:
            return api_error(
                "Invalid task_id.",
                "VALIDATION_ERROR",
                400,
            )

        if not planner.owned_ids(conn, user_id, [planner_task_id]):
            return api_error(
                "Task not found or permission denied.",
                "TASK_NOT_FOUND",
                404,
            )

    cursor = conn.cursor()

    cursor.execute(
        """
        INSERT INTO events (
            user_id,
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
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'calendar')
RETURNING id""",
        (
            user_id,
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
    payload = sent_fields()

    conn = db.get_db()

    data, error = validate_event_input(
        payload,
        user_tz=user_zone(conn, user_id),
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
        SELECT e.id, e.description, e.location, e.category, (c.id IS NOT NULL AND (c.provider = 'ics' OR NOT c.can_write)) AS read_only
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

    for kept in ("description", "location", "category"):          # what the form doesn't have stays as it is
        if kept not in payload:
            data[kept] = existing[kept]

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


@calendar_bp.route("/events/restore/<int:event_id>", methods=["POST"])
@require_auth
def restore_calendar_event(user_id, event_id):
    """Undo for a deleted event. One that was deleted in the other calendar as well is created there again."""
    conn = db.get_db()
    row = conn.execute("SELECT 1 FROM events WHERE id = %s AND user_id = %s AND is_deleted = 1 FOR UPDATE", (event_id, user_id)).fetchone()
    if row is None:
        return api_error("There is nothing to undo.", "NOTHING_TO_UNDO", 409)
    revive_events(conn, user_id, [event_id])
    conn.execute("UPDATE events SET is_deleted = 0, updated_at = CURRENT_TIMESTAMP WHERE id = %s AND user_id = %s", (event_id, user_id))
    queued = calendar_engine.after_local_change(conn, user_id, event_id, "update")
    conn.commit()
    if queued:
        calendar_engine.schedule_push(user_id)
    return jsonify({"message": "Event restored"})


@calendar_bp.route("/apply-schedule", methods=["POST"])
@require_auth
def apply_schedule(user_id):
    import ai  # local import: ai.py depends on modules that use this one

    payload = json_body()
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

    user_tz = user_zone(conn, user_id)

    def moment(block, key):
        return utc_text(datetime.strptime(f"{block['date']} {block[key]}", "%Y-%m-%d %H:%M").replace(tzinfo=user_tz))

    for block in sanitized:
        block["task_id"] = whole_number(block["task_id"])
        block["start"], block["end"] = moment(block, "start_time"), moment(block, "end_time")
        if block["end"] <= block["start"]:
            return api_error(CLOCKS_CHANGE, "VALIDATION_ERROR", 400)
    db.lock_user_schedule(conn, user_id)
    recorder = RevisionRecorder(conn, user_id, "chat_apply", f"Syllabix AI added {count(len(sanitized), 'study block')}")
    owned = planner.owned_ids(conn, user_id, {block["task_id"] for block in sanitized} - {None})
    created_ids = [row["id"] for row in db.each(
        conn,
        """INSERT INTO events (user_id, planner_task_id, title, category, start_time, end_time, source, is_sample)
           VALUES (%s, %s, %s, 'AI Schedule', %s, %s, 'ai',
                   EXISTS (SELECT 1 FROM planner_tasks WHERE id = %s AND is_sample)) RETURNING id""",
        [(user_id, task_id, block["title"], block["start"], block["end"], task_id)
         for block in sanitized for task_id in [block["task_id"] if block["task_id"] in owned else None]])]
    for new_id in created_ids:
        recorder.created("event", new_id)
    queued = calendar_engine.after_local_change(conn, user_id, created_ids, "create")
    revision_id = recorder.finish()
    ai.settle_proposals(conn, user_id, payload.get("message_id"), blocks=blocks)
    conn.commit()
    if queued:
        calendar_engine.schedule_push(user_id)

    return jsonify({
        "message": f"{count(len(created_ids), 'study block')} added to your calendar.",
        "event_ids": created_ids,
        "revision_id": revision_id,
    }), 201

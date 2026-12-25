"""The Weekly Reset: a minute to look back at last week and to sort what is still open.

    GET  /weekly-reset        the page: what got done, and what was due before this week and is still open
    POST /weekly-reset        a form or JSON: {move: "all" | [ids]} | {archive: "all" | [ids]} | {done: true}

It looks back at the last week that is over, as the student's calendar counts weeks. The dashboard offers it until it is done
or skipped, once a week, and only if there is something to see. It praises or keeps quiet: nothing in it counts what was
missed, and a quiet week is just a quiet week. Sample data is nobody's week, so it is left out.

Moving and archiving are revisions like a Rebalance, so they can be undone right away or later.
"""
from datetime import datetime, timedelta, timezone

from flask import Blueprint, jsonify, redirect, render_template, request

import calendar_engine
import db
import overdue
import planner
from analytics_engine import grace_streak
from api import json_body, truthy, wants_json, whole_number
from auth import require_auth, require_auth_page
from planner_nlp import next_occurrence
from revisions import RevisionRecorder
from scheduling_data import STUDY_BLOCK_SOURCES, task_deadline
from settings_store import get_settings
from timezones import clock, day_bounds, plausible, to_local, user_zone, utc_text

weekly_reset_bp = Blueprint("weekly_reset", __name__)

SHOWN_DONE = 6          # titles of finished tasks
SHOWN_OPEN = 30         # unfinished ones with buttons of their own; "all" means all


# ---------------------------------------------------------------------------
# The arithmetic of weeks
# ---------------------------------------------------------------------------

def week_start(day, starts_on="sunday"):
    """The first day of the week that ``day`` is in."""
    return day - timedelta(days=(day.weekday() + (starts_on != "monday")) % 7)


def last_week(today, starts_on="sunday"):
    """``(first day, first day after it)`` of the last week that is over."""
    this_week = week_start(today, starts_on)
    return this_week - timedelta(days=7), this_week


def next_time(due_date, due_time, recurrence, now):
    """When an unfinished task is due after it was moved: the next time its weekday comes round, at the same time of day.
    So a week that was spread out stays spread out, nothing lands in the past, and nothing is more than a week away. A task
    that repeats takes its next turn instead."""
    today = now.date()

    def turn(first):
        if recurrence:
            return next_occurrence(recurrence, first)
        return first + timedelta(days=(due_date.weekday() - first.weekday()) % 7)
    day = turn(today)
    return day if task_deadline(day, due_time, now.tzinfo) > now else turn(today + timedelta(days=1))


# ---------------------------------------------------------------------------
# Looking back
# ---------------------------------------------------------------------------

def _count(count, what):
    return f"{count} {what}{'' if count == 1 else 's'}"


def _duration(minutes):
    hours, rest = divmod(minutes, 60)
    return " ".join(filter(None, [f"{hours} h" if hours else "", f"{rest} min" if rest else ""]))


def _headline(back):
    """Last week in a few words, for the dashboard."""
    facts = [_count(back["tasks_done"], "task") + " done" if back["tasks_done"]
             else _count(back["steps_done"], "step") + " done" if back["steps_done"] else "",
             _duration(back["focus_minutes"]) + " of focus" if back["focus_minutes"] else ""]
    return "Last week: " + (" and ".join(filter(None, facts)) or "a quiet one")


def _word(days, open_tasks):
    if days >= 5:
        return "A strong, steady week."
    if days >= 3:
        return "A good rhythm."
    if days:
        return "Every bit counts."
    return "A quiet week. Those are fine too." if open_tasks else "A quiet week. This one starts fresh."


def look_back(conn, user_id, now, starts_on):
    """What got done in the last week that is over."""
    tz, (first, after) = now.tzinfo, last_week(now.date(), starts_on)
    span = day_bounds(first, tz)[0], day_bounds(after, tz)[0]
    done = conn.execute(
        """SELECT title, parent_id, completed_at FROM planner_tasks
            WHERE user_id = %s AND is_deleted = 0 AND completed = 1 AND NOT is_sample AND completed_at >= %s AND completed_at < %s
            ORDER BY priority, completed_at DESC""", (user_id, *span)).fetchall()
    sessions = [(to_local(s["completed_at"], tz).date(), s["duration_minutes"]) for s in conn.execute(
        """SELECT completed_at, duration_minutes FROM focus_sessions
            WHERE user_id = %s AND status = 'completed' AND NOT is_sample AND completed_at IS NOT NULL""", (user_id,)).fetchall()]
    minutes = {}
    for day, spent in sessions:
        minutes[day] = minutes.get(day, 0) + spent
    active = {to_local(t["completed_at"], tz).date() for t in done} | {day for day in minutes if minutes[day]}
    days = [first + timedelta(days=i) for i in range(7)]
    focus, before = (sum(minutes.get(day - timedelta(days=back), 0) for day in days) for back in (0, 7))
    tasks = [t["title"] for t in done if t["parent_id"] is None]
    return {
        "first": first, "last": days[-1], "tasks_done": len(tasks), "steps_done": len(done) - len(tasks),
        "titles": tasks[:SHOWN_DONE], "more": max(0, len(tasks) - SHOWN_DONE), "focus_minutes": focus,
        "more_focus": focus - before if focus > before > 0 else 0,           # less than the week before is not worth a word
        "days": [{"date": day, "active": day in active, "minutes": minutes.get(day, 0)} for day in days],
        "days_active": sum(day in active for day in days),
        "streak": grace_streak(minutes, now.date())["current"],
    }


def unfinished(conn, user_id, now, starts_on):
    """The open tasks that were due before this week, each with the day it would move to. The latest ones come first."""
    today, this_week = now.date(), week_start(now.date(), starts_on)
    out = []
    for t in conn.execute(
            """SELECT id, title, subject, priority, due_date, due_time, recurrence FROM planner_tasks
                WHERE user_id = %s AND parent_id IS NULL AND is_deleted = 0 AND completed = 0 AND NOT is_sample AND due_date < %s
                ORDER BY due_date DESC, priority, id""", (user_id, this_week.isoformat())).fetchall():
        due = task_deadline(t["due_date"], t["due_time"], now.tzinfo)
        if due is None or not plausible(due):
            continue
        moves_to = next_time(due.date(), t["due_time"], t["recurrence"], now)
        out.append({**t, "was_due": overdue.was_due(due.date(), today), "moves_to": moves_to,
                    "moves_label": "today" if moves_to == today else "tomorrow" if moves_to == today + timedelta(days=1)
                    else moves_to.strftime("%A")})
    return out


# ---------------------------------------------------------------------------
# Sorting what is left
# ---------------------------------------------------------------------------

def move(conn, user_id, tasks, now):
    """Give ``tasks`` (of ``unfinished``) their new day. Late steps go along, but not beyond their task."""
    new_days = {t["id"]: t["moves_to"] for t in tasks}
    for step in conn.execute(
            """WITH RECURSIVE steps AS (
                   SELECT id, id AS top FROM planner_tasks WHERE user_id = %s AND id = ANY(%s)
                   UNION
                   SELECT t.id, s.top FROM planner_tasks t JOIN steps s ON t.parent_id = s.id WHERE t.is_deleted = 0)
               SELECT t.id, s.top, t.due_date, t.due_time FROM steps s JOIN planner_tasks t ON t.id = s.id
                WHERE s.id <> s.top AND t.completed = 0 AND t.due_date < %s""",
            (user_id, list(new_days), now.date().isoformat())).fetchall():
        due = task_deadline(step["due_date"], step["due_time"], now.tzinfo)
        if due is not None and plausible(due):
            new_days[step["id"]] = min(next_time(due.date(), step["due_time"], None, now), new_days[step["top"]])
    recorder = RevisionRecorder(conn, user_id, "weekly_reset")
    before = recorder.capture("task", new_days)
    conn.cursor().executemany(
        "UPDATE planner_tasks SET due_date = %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s AND user_id = %s",
        [(day.isoformat(), task_id, user_id) for task_id, day in new_days.items()])
    for task_id in new_days:
        recorder.updated("task", task_id, before[task_id])
    summary = f"Moved {_count(len(tasks), 'task')} to the days ahead"
    return {"revision_id": recorder.finish(summary), "summary": summary, "needs_push": False}


def archive(conn, user_id, tasks, now):
    """Put ``tasks`` with their steps out of sight, and take their coming study blocks out of the calendar."""
    ids = planner._family(conn, user_id, [t["id"] for t in tasks])
    blocks = [r["id"] for r in conn.execute(
        """SELECT id FROM events WHERE user_id = %s AND is_deleted = 0 AND source = ANY(%s) AND planner_task_id = ANY(%s)
              AND start_time >= %s FOR UPDATE""", (user_id, list(STUDY_BLOCK_SOURCES), ids, utc_text(now))).fetchall()]
    recorder = RevisionRecorder(conn, user_id, "weekly_reset")
    before = {"task": recorder.capture("task", ids), "event": recorder.capture("event", blocks)}
    conn.execute("""UPDATE planner_tasks SET is_deleted = 1, archived_at = %s, updated_at = CURRENT_TIMESTAMP
                     WHERE user_id = %s AND id = ANY(%s)""", (now, user_id, ids))
    conn.execute("UPDATE events SET is_deleted = 1, updated_at = CURRENT_TIMESTAMP WHERE user_id = %s AND id = ANY(%s)", (user_id, blocks))
    needs_push = calendar_engine.after_local_change(conn, user_id, blocks, "delete")
    for kind, snapshots in before.items():
        for entity_id, snapshot in snapshots.items():
            recorder.updated(kind, entity_id, snapshot)
    summary = f"Archived {_count(len(tasks), 'task')}"
    return {"revision_id": recorder.finish(summary), "summary": summary, "needs_push": needs_push}


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------

def card(conn, user_id, now, settings):
    """What the dashboard offers: None if the reset is done or skipped already, or if there is nothing to look at."""
    starts_on = settings["week_start"]
    seen = conn.execute("SELECT weekly_reset_week FROM users WHERE id = %s", (user_id,)).fetchone()["weekly_reset_week"]
    if seen is not None and seen >= last_week(now.date(), starts_on)[0]:
        return None
    back, left = look_back(conn, user_id, now, starts_on), len(unfinished(conn, user_id, now, starts_on))
    return {"headline": _headline(back), "left": left} if left or back["days_active"] else None


def _now(conn, user_id):
    settings = get_settings(conn, user_id)
    return datetime.now(user_zone(conn, user_id)), settings["week_start"], settings["time_format"] == "24h"


@weekly_reset_bp.route("/weekly-reset", methods=["GET"])
@require_auth_page
def weekly_reset_page(user_id):
    conn = db.get_db()
    now, starts_on, use_24h = _now(conn, user_id)
    back, left = look_back(conn, user_id, now, starts_on), unfinished(conn, user_id, now, starts_on)
    for t in left:
        t["at"] = "" if t["due_time"] in (None, "", "23:59") else clock(task_deadline(t["moves_to"], t["due_time"], now.tzinfo), use_24h)
    return render_template("weekly_reset.html", back=back, left=left[:SHOWN_OPEN], left_count=len(left),
                           word=_word(back["days_active"], left), waiting_word=_count(len(left), "task"))


def _chosen(value, tasks):
    """The tasks that were asked for. One that is done, gone or somebody else's by now is simply not among them."""
    if value == "all":
        return tasks
    wanted = {whole_number(v) for v in (value if isinstance(value, list) else [value])}
    return [t for t in tasks if t["id"] in wanted]


@weekly_reset_bp.route("/weekly-reset", methods=["POST"])
@require_auth
def weekly_reset_action(user_id):
    sent = json_body() if request.is_json else request.form
    conn = db.get_db()
    now, starts_on, _use_24h = _now(conn, user_id)
    if truthy(sent.get("done")):
        conn.execute("UPDATE users SET weekly_reset_week = %s WHERE id = %s", (last_week(now.date(), starts_on)[0], user_id))
        conn.commit()
        return jsonify({"success": True}) if wants_json() else redirect("/dashboard")
    db.lock_user_schedule(conn, user_id)
    result = {"revision_id": None, "summary": "Nothing was left to change", "needs_push": False}
    for act, name in (move, "move"), (archive, "archive"):
        tasks = _chosen(sent.get(name), unfinished(conn, user_id, now, starts_on)) if sent.get(name) else []
        if tasks:
            result = act(conn, user_id, tasks, now.astimezone(timezone.utc) if act is archive else now)
            break
    conn.commit()
    if result.pop("needs_push"):
        calendar_engine.schedule_push(user_id)
    if not wants_json():
        return redirect("/weekly-reset")
    return jsonify({"success": True, **result, "left": len(unfinished(conn, user_id, now, starts_on))})

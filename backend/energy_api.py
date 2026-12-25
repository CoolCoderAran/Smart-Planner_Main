"""Energy for today: the student picks a level on the dashboard, and the study blocks that are still ahead today follow.

    POST /api/energy    {level: "low" | "okay" | "high"}    plans today for it (energy.py), right away and as one revision
                        {level: null}                       takes that back

There is one row per student (daily_energy): today's level, what to say about it, and the revision that takes it back. The next
level replaces it, and the dashboard of another day deletes it. So this is never a diary: the history of changes and the request
metrics say that a day was planned again, but not how somebody felt.

Every level starts from the day as it was before the first one. What the student has moved by hand since then stays where it is,
and so does every task that has begun. As long as a level other than "okay" counts, no plan of the week fills or empties today
again (hold).
"""
from __future__ import annotations

from datetime import datetime, timezone

from flask import Blueprint, jsonify

import calendar_engine
import db
import energy
import rebalance
import revisions
import rules_api
import scheduling_data
import settings_store
import throttle
import trust
from ai_metrics import Timer, log_request
from api import api_error, json_body
from auth import require_auth
from timezones import clock, to_local, user_zone, utc_text

energy_bp = Blueprint("energy", __name__)

PER_MINUTE, PER_DAY = 20, 200       # one takes about 0.2 s of a processor; guests share it with everybody at their place
TITLE = 60                  # characters of a title in a message

# Why nothing moved or was added (energy.Day.why): what to say then.
REASONS = {
    "empty": ("Nothing is planned for the rest of today.", "Enjoy the lighter day."),
    "light": ("Your day is light already.", ""),
    "due": ("Your day stays as it is.", "What’s left is due today."),
    "stuck": ("Your day stays as it is.", "The next days have no time for it before it’s due."),
    "gap": ("There’s no free gap left today.", ""),
    "nothing": ("Nothing else is open.", "Every task has its time already, or waits for another one."),
}


# ---------------------------------------------------------------------------
# What is saved
# ---------------------------------------------------------------------------

def current(conn, user_id, now):
    """The row of the level that counts today, or None: also if it was taken back in the history. ``now`` in local time."""
    row = conn.execute(
        """SELECT e.day, e.level, e.note, e.revision_id, r.status FROM daily_energy e LEFT JOIN ai_revisions r ON r.id = e.revision_id
            WHERE e.user_id = %s""", (user_id,)).fetchone()
    return row if row and row["day"] == now.date() and row["status"] in (None, "applied") else None


def card(conn, user_id, now):
    """Today's level for the dashboard, or None if there is none yet. One of another day is deleted."""
    row = current(conn, user_id, now)
    if row is None:
        if conn.execute("DELETE FROM daily_energy WHERE user_id = %s AND day <> %s", (user_id, now.date())).rowcount:
            conn.commit()
        return None
    spans = [_span(r, now.tzinfo) for r in conn.execute(
        """SELECT start_time, end_time FROM events WHERE user_id = %s AND is_deleted = 0 AND is_all_day = 0 AND source = ANY(%s)
              AND planner_task_id IS NOT NULL AND end_time > %s AND start_time < %s""",
        (user_id, list(scheduling_data.STUDY_BLOCK_SOURCES), utc_text(now), utc_text(energy.midnight(now)))).fetchall()]
    return {"level": row["level"], "note": row["note"], "undo": row["revision_id"] is not None,
            "minutes_left": sum(int((end - max(start, now)).total_seconds() // 60) for start, end in filter(None, spans))}


def _span(row, tz):
    """When a study block starts and ends in local time, or None: a stored time may be unreadable."""
    start, end = to_local(row["start_time"], tz), to_local(row["end_time"], tz)
    return (start, end) if start and end and start < end else None


# ---------------------------------------------------------------------------
# What came of it, in words
# ---------------------------------------------------------------------------

def _day_word(day, today):
    return "tomorrow" if (day - today).days == 1 else day.strftime("%A")


def _listed(names):
    return names[0] if len(names) == 1 else " and ".join(names) if len(names) == 2 else f"{names[0]}, {names[1]} and {len(names) - 2} more"


def note(level, day, titles, now, limit, use_24h=False):
    """A short line about the day and the details: ``{"head", "text"}``. ``titles``: {task id: title}; ``limit``: the student's daily one."""
    def name(task):
        title = titles[task]
        return f"“{title if len(title) <= TITLE else title[:TITLE - 1].rstrip() + '…'}”"
    today, away, here = now.date(), {}, []              # what went to other days (when first), and what is new today
    for was, block in day.changes:
        if block and block.start.date() > today and (was is None or was.start.date() == today):
            away.setdefault(block.task, block.start)
        elif block and block.start.date() == today and (was is None or was.start.date() > today):
            here.append(block)
    first = min(here, key=lambda b: b.start, default=None)

    if not titles:
        head, text = "Nothing to plan yet.", "Add a task and pick your level again."
    elif day.fresh and here:
        head = {"low": "A light day", "okay": "Here’s your day", "high": "A full day"}[level] + f": {day.after} min of study."
        text = f"{name(first.task)} comes first, at {clock(first.start, use_24h)}."
    elif level == "okay":
        head = f"As planned: {day.after} min of study today." if day.after else "As planned: no study blocks left today."
        text = ""
    elif away:
        rest = {b.task for _was, b in day.changes if b and b.start.date() == today}
        moved = _listed([("the rest of " if task in rest else "") + name(task) for task in away])
        days = {start.date() for start in away.values()}
        where = "later days" if len(days) > 1 else _day_word(min(days), today)
        if len(away) == 1:
            where += f", {clock(away.popitem()[1], use_24h)}"
        head, text = f"Lighter now: {day.after} instead of {day.before} min.", f"{moved[0].upper()}{moved[1:]} moved to {where}."
    elif here and level == "high":
        head = f"More today: {day.after} instead of {day.before} min." if day.before else f"{day.after} min of study today."
        text = f"{_listed([name(b.task) for b in here])} {'comes' if len(here) == 1 else 'come'} on top"
        text += f", at {clock(first.start, use_24h)}." if len(here) == 1 else "."
    elif here:
        head, text = "Same work, lighter pace.", f"{REASONS[day.why][1]} It’s in short blocks now, with breaks in between."
    elif day.why == "limit":
        head, text = "Your day is full already.", f"More would go over your daily limit of {limit} min."
    else:
        head, text = REASONS[day.why]
    return {"head": head, "text": text}


# ---------------------------------------------------------------------------
# Choosing a level
# ---------------------------------------------------------------------------

@energy_bp.route("/api/energy", methods=["POST"])
@require_auth
def choose(user_id):
    data = json_body()
    level = data.get("level")
    if "level" not in data or level is not None and level not in energy.LEVELS:
        return api_error("Pick low, okay or high.", "VALIDATION_ERROR", 400)
    refused = level and throttle.quota_error("energy plans", user_id, PER_MINUTE, PER_DAY)
    if refused:
        return api_error(refused, "RATE_LIMITED", 429)
    conn, timer = db.get_db(), Timer()
    now = datetime.now(timezone.utc).astimezone(user_zone(conn, user_id))
    try:
        push = _plan_today(conn, user_id, level, now)
    except (rebalance.StalePlanError, revisions.ConflictError):         # the student moved a block at the same moment
        conn.rollback()
        log_request(user_id, "energy", "stale", error_code="PLAN_STALE", latency_ms=timer.ms)
        return api_error("Your schedule changed in the meantime. Try again.", "PLAN_STALE", 409)
    conn.commit()
    if push:
        calendar_engine.schedule_push(user_id)
    log_request(user_id, "energy", "ok", latency_ms=timer.ms)
    return jsonify({"success": True, "energy": card(conn, user_id, now)})


def _plan_today(conn, user_id, level, now):
    """Take back what the last level did and plan today for the new one, all in the caller's transaction. Returns whether a
    connected calendar has to hear about it."""
    db.lock_user_schedule(conn, user_id)
    last = current(conn, user_id, now)
    push = _take_back(conn, user_id, last["revision_id"], now) if last and last["revision_id"] else False
    if level is None:
        conn.execute("DELETE FROM daily_energy WHERE user_id = %s", (user_id,))
        return push
    tasks, events, _existing, cfg, meta = scheduling_data.load_inputs(conn, user_id, now=now, overrides={"horizon_days": energy.DAYS})
    rules, _skipped = rules_api.active_rules(conn, user_id)
    blocks, rows = _on_calendar(conn, user_id, cfg, meta["review_map"])
    day = energy.replan(level, tasks, events, blocks, cfg, rules, meta["sustainable_daily_minutes"])
    titles = {t.id: t.title for t in tasks}
    changes = [(rows[was.id] if was else None, _as_written(block, was and rows[was.id], titles, meta["review_map"]) if block else None)
               for was, block in day.changes]
    rebalance.check_tasks(conn, user_id, [block for _row, block in changes if block])
    saved = rebalance.write_changes(conn, user_id, changes, "day", f"Planned today again: {day.after} min of study")
    words = note(level, day, titles, cfg.now, cfg.max_daily_minutes, settings_store.get_settings(conn, user_id)["time_format"] == "24h")
    conn.execute(
        """INSERT INTO daily_energy (user_id, day, level, note, revision_id) VALUES (%s, %s, %s, %s, %s)
           ON CONFLICT (user_id) DO UPDATE SET day = EXCLUDED.day, level = EXCLUDED.level, note = EXCLUDED.note,
                                               revision_id = EXCLUDED.revision_id""",
        (user_id, now.date(), level, revisions.jsonb(words), saved["revision_id"]))
    return push or saved["needs_push"]


def _take_back(conn, user_id, revision_id, now):
    """Put the study blocks back to where they were before the last level. What was changed since then stays as it is, and so do all
    blocks of a task if one of them has begun, or would have: the past can't be planned again."""
    _revision, steps, conflicts = revisions.plan_revert(conn, user_id, revision_id)
    begun, moment = set(), utc_text(now)
    for item in steps + conflicts:
        for snapshot in (item["current"], item["target"]):
            if snapshot and not snapshot["is_deleted"] and snapshot["start_time"] < moment:
                begun.add(snapshot["planner_task_id"])
    leave = [item["item_id"] for item in steps + conflicts
             if item in conflicts or (item["current"] or item["target"] or {}).get("planner_task_id") in begun]
    return revisions.revert(conn, user_id, revision_id, resolutions=dict.fromkeys(leave, revisions.KEEP_MANUAL))["needs_push"]


def _on_calendar(conn, user_id, cfg, review_map):
    """The study blocks from now on for energy.py, and their rows by id. A review belongs to the short task that the scheduler
    makes of it (fsrs_scheduler), not to the task that it reviews."""
    rows = {r["id"]: r for r in scheduling_data.study_blocks_since(conn, user_id, utc_text(cfg.now))}
    reviews = {review["task_id"]: task for task, review in review_map.items()}
    blocks = []
    for r in rows.values():
        task, span = r["planner_task_id"], _span(r, cfg.tz)
        if span:
            blocks.append(energy.Block(reviews.get(task, task) if r["title"].startswith("Review: ") else task, *span, r["id"]))
    return blocks, rows


def _as_written(block, row, titles, review_map):
    """A block for rebalance.write_changes. One that is on the calendar keeps its title."""
    review = review_map.get(block.task)
    out = {"task_id": review["task_id"] if review else block.task, "title": titles[block.task],
           "start_utc": utc_text(block.start), "end_utc": utc_text(block.end)}
    if row:
        out["name"] = row["title"]
    elif review:
        out["kind"] = "review"
    return out


# ---------------------------------------------------------------------------
# For the plans of the week
# ---------------------------------------------------------------------------

def guards_today(conn, user_id, now):
    """Is there a level today that no other plan may undo?"""
    row = current(conn, user_id, now)
    return row is not None and row["level"] != "okay"


def hold(conn, user_id, inputs, rules):
    """``inputs`` (scheduling_data.load_inputs) without today if the student has picked a level for it, and today's blocks as a plan
    has them, for :func:`add_today`."""
    tasks, events, existing, cfg, meta = inputs
    if not guards_today(conn, user_id, cfg.now):
        return inputs, []
    blocks, _rows = _on_calendar(conn, user_id, cfg, meta["review_map"])
    rest, closed, later, held = energy.hold(tasks, events, blocks, cfg, rules)
    titles = {t.id: t.title for t in tasks}
    due = {t.id: t.deadline for t in tasks}
    option = {"blocks": [{
        "task_id": b.task, "title": titles[b.task], "start": b.start.isoformat(), "end": b.end.isoformat(),
        "start_utc": utc_text(b.start), "end_utc": utc_text(b.end), "date": b.start.date().isoformat(), "minutes": b.minutes,
        "late": due[b.task] is not None and b.end > due[b.task]} for b in held]}
    trust.explain_option(option, tasks, cfg, rules)
    return (rest, closed, [tuple(b[:3]) for b in later], cfg, meta), option["blocks"]


def add_today(options, held, cfg):
    """Put today's blocks in front of plans that were made without them."""
    minutes = sum(b["minutes"] for b in held)
    for option in options if held else ():
        option["blocks"] = held + option["blocks"]
        option["day_metrics"][0].update(scheduled_minutes=minutes, blocks=len(held), load_ratio=round(minutes / cfg.max_daily_minutes, 3))

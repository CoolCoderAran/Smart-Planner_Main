"""Focus Mode Execution Cockpit: JSON endpoints that connect a focus session to the scheduler.

The original Focus routes (focus.py: /focus, /focus/start|pause|resume|complete|abandon|active,
notes, stats, history) are unchanged; this module only adds:

    GET  /focus/cockpit?task_id=          the task (subtasks, notes), calibrated length, why MCTS
                                          placed it now, FSRS interval previews, and the Next Up queue
    POST /focus/heartbeat                 {session_id, active_seconds}  crash-safe "still here" + drift
    POST /focus/extend                    {session_id, minutes}  +5 / +15 to a timed session (+ drift)
    GET  /focus/drift?session_id=         has the session overrun its MCTS slot into something else?
    POST /focus/drift/shift               {session_id}  Minimal Churn re-plan of the rest of today,
                                          applied through the revision log (Undo stays safe)
    POST /focus/checkin                   {session_id, outcome: done|progress|followup, rating?,
                                           reflection?, followup_title?}  post-session check-in
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from flask import Blueprint, current_app, jsonify, request

import db
import focus
import focus_drift
import fsrs_scheduler
import overdue
import planner
import planner_view
import scheduling_data
import settings_store
import telemetry_engine
import trust
from api import api_error, json_body, whole_number
from auth import require_auth
from timezones import clock, day_label, minutes_of_day, moment_label, parse_utc, user_zone, utc_text

focus_cockpit_bp = Blueprint("focus_cockpit", __name__, url_prefix="/focus")

QUEUE_SIZE = 5
QUEUE_DAYS = 2              # study blocks of today and tomorrow
MAX_EXTEND = 60
REFLECTION_MAX = 280
REVIEW_WORDS = ("review", "revise", "revision")
OUTCOMES = ("done", "progress", "followup")


_SESSION_COLS = """id, task_id, started_at, paused_at, total_paused_seconds, planned_minutes, mode, status,
                   pause_count, extended_minutes, est_minutes, calibrated_minutes, duration_minutes, outcome"""


def _session(conn, user_id, session_id, lock=False):
    if session_id is None:
        return None
    return conn.execute(f"SELECT {_SESSION_COLS} FROM focus_sessions WHERE id = %s AND user_id = %s"
                        + (" FOR UPDATE" if lock else ""), (session_id, user_id)).fetchone()


def timing(row, now):
    """(elapsed_seconds, planned_end or None, projected_end) of a session at ``now``."""
    started = parse_utc(row["started_at"])
    paused = row["total_paused_seconds"] or 0
    paused_at = parse_utc(row["paused_at"])
    if paused_at:
        paused += max(0, (now - paused_at).total_seconds())
    elapsed = max(0.0, (now - started).total_seconds() - paused)
    planned = row["planned_minutes"]
    planned_end = started + timedelta(seconds=paused + planned * 60) if planned else None
    remaining = max(0.0, planned * 60 - elapsed) if planned else 0.0
    return elapsed, planned_end, now + timedelta(seconds=remaining)


# ---------------------------------------------------------------------------
# Cockpit context
# ---------------------------------------------------------------------------

def _open_tasks(conn, user_id):
    return {r["id"]: dict(r) for r in conn.execute(
        """SELECT id, parent_id, title, subject, due_date, due_time, priority, estimated_minutes, notes,
                  calibration_opt_out, origin
             FROM planner_tasks WHERE user_id = %s AND is_deleted = 0 AND completed = 0""",
        (user_id,),
    ).fetchall()}


def _within(label):
    """ "Tomorrow 5:00 PM" in the middle of a sentence"""
    return label[0].lower() + label[1:] if label.startswith(("Today", "Tomorrow")) else label


def _due_label(task, tz, today, use_24h=False):
    deadline = scheduling_data.task_deadline(task.get("due_date"), task.get("due_time"), tz)
    if deadline is None:
        return None
    local = deadline.astimezone(tz)
    if local.date() < today:
        return f"Was due {overdue.was_due(local.date(), today)}"
    return "Due " + _within(moment_label(local, today, use_24h) if task.get("due_time") else day_label(local.date(), today))


def _with_parents(open_tasks, tid):
    """A step, the task it belongs to, and so on."""
    chain = []
    while tid in open_tasks and tid not in chain:
        chain.append(tid)
        tid = open_tasks[tid]["parent_id"]
    return chain


def next_up(open_tasks, blocks, tz, now, needs=(), use_24h=False):
    """What to do next, the same on the dashboard and in Focus Mode: the tasks with a study block now or later today or tomorrow, in
    that order, then the Planner's order (due date, priority) for the rest. ``needs``: pairs of a task and the one that has to be done
    before it. That one comes first, so whatever is at the top can be started."""
    today = now.astimezone(tz).date()
    spans, before = {}, {}
    for tid, s, e in blocks:
        spans.setdefault(tid, (s, e))
    for tid, needed in needs:
        if needed in open_tasks:
            before.setdefault(tid, []).append(needed)
    queue, seen = [], set()

    def add(tid, needed_for=None):
        if tid in seen or len(queue) >= QUEUE_SIZE:
            return
        seen.add(tid)
        task = open_tasks[tid]
        for needed in [n for one in _with_parents(open_tasks, tid) for n in before.get(one, ())]:    # a step waits for what its task waits for
            add(needed, task["title"])
        if len(queue) >= QUEUE_SIZE:
            return
        start, end = spans.get(tid, (None, None))
        live = bool(start) and start <= now < end
        label = f"Now · until {clock(end, use_24h)}" if live else moment_label(start, today, use_24h) if start \
            else f"Needed for “{needed_for}”" if needed_for else _due_label(task, tz, today, use_24h) or "No due date"
        queue.append({"task_id": tid, "title": task["title"], "subject": task["subject"] or "",
                      "minutes": int((end - start).total_seconds() // 60) if start else task["estimated_minutes"], "label": label,
                      "source": "mcts" if start else "planner", "start": start and start.isoformat(), "end": end and end.isoformat(),
                      "live": live})

    for tid in spans:
        if tid in open_tasks:
            add(tid)
    shown = {one for tid in seen for one in _with_parents(open_tasks, tid)}         # with a step, its task is there as well
    rest = [t for t in open_tasks.values() if t["parent_id"] is None and t["id"] not in shown
            and t["subject"] not in scheduling_data.EXCLUDED_TASK_SUBJECTS and t.get("origin") != "google"]
    for t in sorted(rest, key=lambda t: (str(t["due_date"] or "9999-12-31"), t["priority"] or 2, str(t["due_time"] or "23:59"), t["id"])):
        add(t["id"])
    return queue


def queue_of(conn, user_id, tz, now, use_24h=False):
    """:func:`next_up` for a student."""
    return next_up(_open_tasks(conn, user_id), planner_view._study_blocks(conn, user_id, tz, now, QUEUE_DAYS), tz, now,
                   scheduling_data.dependency_edges(conn, user_id), use_24h)


def _rule_chips(conn, user_id, task_row, start, end):
    """The student's rule that says most about this time, as a short chip. (One that has nothing to do with the task is no reason.)"""
    try:
        rc = planner_view._RuleContext(conn, user_id)
    except Exception:  # noqa: BLE001 - rules are optional context
        conn.rollback()
        current_app.logger.exception("Rule context failed for the focus cockpit")
        return [], None
    if not rc.bindings:
        return [], rc
    about, rule = trust.telling_rule(rc, task_row, start, end) or ("breaks", None)
    return ([] if about == "breaks" else [f"Your {'wish' if about == 'wish' else 'rule'}: {trust.rule_words(rule)}"]), rc


def why_now(conn, user_id, task, tz, now, blocks, use_24h=False):
    """Short reasons this task is the thing to do now, e.g. ['Peak focus window', 'Unlocks Lab Report']."""
    prefs = scheduling_data.get_prefs(conn, user_id)
    family = {task["id"]} | {s["id"] for s in task.get("subtasks", [])}
    block = next(((s, e) for tid, s, e in blocks if tid in family and e > now), None)
    chips, detail = [], []
    if block:
        s, e = block
        chips.append(f"Scheduled block until {clock(e, use_24h)}" if s <= now else
                     f"Scheduled for {_within(moment_label(s, now.astimezone(tz).date(), use_24h))}")
    at = (block[0] if block and block[0] > now else now).astimezone(tz)
    m = at.hour * 60 + at.minute
    if minutes_of_day(prefs["peak_start"]) <= m < minutes_of_day(prefs["peak_end"]):
        chips.append("Peak focus window")
    dependents = [r["title"] for r in conn.execute(
        """SELECT t.title FROM task_dependencies d JOIN planner_tasks t ON t.id = d.task_id
            WHERE d.user_id = %s AND d.depends_on_task_id = %s AND t.is_deleted = 0 AND t.completed = 0
            ORDER BY t.due_date NULLS LAST, t.id""",
        (user_id, task["id"]),
    ).fetchall()]
    if dependents:
        chips.append(f"Unlocks {dependents[0]}" + (f" +{len(dependents) - 1}" if len(dependents) > 1 else ""))
    due = _due_label(task, tz, now.astimezone(tz).date(), use_24h)
    if due:
        chips.append(due)
    start, end = block if block else (now, now + timedelta(minutes=max(15, int(task.get("estimated_minutes") or 30))))
    rule_chips, rc = _rule_chips(conn, user_id, task, start, end)
    chips.extend(rule_chips)
    if block:
        try:
            detail = planner_view._placement_reasons(rc, prefs, task, block[0], block[1], tz)
        except Exception:  # noqa: BLE001
            current_app.logger.exception("Placement reasons failed for the focus cockpit")
    return {"chips": chips, "headline": " · ".join(chips[:3]), "detail": detail,
            "block": {"start": block[0].isoformat(), "end": block[1].isoformat()} if block else None}


def memory_info(conn, user_id, task, now):
    """FSRS: is this an exam / quiz / review unit, and what would each rating schedule?"""
    state_row = fsrs_scheduler.get_state(conn, user_id, task["id"])
    text = f"{task['title']} {task.get('subject') or ''}".lower()
    suggested = fsrs_scheduler.looks_like_memory_unit(task["title"], task.get("subject") or "") \
        or any(w in text for w in REVIEW_WORDS)
    state = fsrs_scheduler._state(state_row) if state_row else fsrs_scheduler.MemoryState()
    retention = state_row["desired_retention"] if state_row else fsrs_scheduler.DEFAULT_RETENTION
    return {"enabled": state_row is not None, "suggested": suggested, "rate": state_row is not None or suggested,
            "preview": fsrs_scheduler.preview_intervals(state, now, retention),
            "state": fsrs_scheduler.state_to_dict(state_row, now) if state_row else None}


@focus_cockpit_bp.route("/cockpit", methods=["GET"])
@require_auth
def cockpit(user_id):
    conn = db.get_db()
    tz = user_zone(conn, user_id)
    now = datetime.now(timezone.utc)
    use_24h = settings_store.uses_24h(conn, user_id)
    out = {"queue": queue_of(conn, user_id, tz, now, use_24h), "task": None, "timezone": str(tz)}
    task_id = whole_number(request.args.get("task_id"))
    if task_id is None:
        return jsonify(out)
    task = planner._task_response(conn, task_id, user_id)
    if task is None or task.get("is_deleted"):
        return api_error("Task not found.", "TASK_NOT_FOUND", 404, **out)
    import cognitive_api
    profile = telemetry_engine.get_profile(conn, user_id, tz=tz)
    conn.commit()
    out["task"] = {
        "id": task["id"], "title": task["title"], "subject": task["subject"] or "",
        "estimated_minutes": task["estimated_minutes"], "notes": task["notes"] or "",
        "completed": bool(task["completed"]), "priority": task["priority"],
        "subtasks": [{"id": s["id"], "title": s["title"], "completed": bool(s["completed"])}
                     for s in task["subtasks"]],
        "calibration": cognitive_api.calibration_for(profile, task),
        "why": why_now(conn, user_id, task, tz, now, planner_view._study_blocks(conn, user_id, tz, now, QUEUE_DAYS), use_24h),
        "memory": memory_info(conn, user_id, task, now),
        "focus_minutes": conn.execute(
            "SELECT COALESCE(SUM(duration_minutes), 0) AS m FROM focus_sessions "
            "WHERE user_id = %s AND task_id = %s AND status = 'completed'", (user_id, task_id),
        ).fetchone()["m"],
    }
    return jsonify(out)


# ---------------------------------------------------------------------------
# Heartbeat, extend, drift
# ---------------------------------------------------------------------------

def _upcoming_today(conn, user_id, tz, now):
    end_of_day = datetime.combine(now.astimezone(tz).date() + timedelta(days=1), datetime.min.time(), tzinfo=tz)
    items = []
    for r in conn.execute(scheduling_data.VISIBLE_EVENT_SQL,
                          (user_id, utc_text(now), utc_text(end_of_day))).fetchall():
        span = scheduling_data.event_span(r, tz)
        if r["hidden"] or r["is_all_day"] or r["transparency"] == "transparent" or span is None:
            continue
        block = r["source"] in scheduling_data.STUDY_BLOCK_SOURCES and r["planner_task_id"] is not None
        title = r["title"] or ("Study block" if block else "Calendar event")
        if block and title.startswith("Study: "):
            title = title[len("Study: "):]
        items.append(focus_drift.Upcoming(title, *span, "block" if block else "event", r["planner_task_id"]))
    return items


def _slot(conn, user_id, row, tz, now):
    """The MCTS study block this session runs in: the task's block that started before now and
    did not end before the session started."""
    if not row["task_id"]:
        return None
    started = parse_utc(row["started_at"])
    best = None
    for tid, s, e in planner_view._study_blocks(conn, user_id, tz, started - timedelta(hours=12), 1):
        if tid == row["task_id"] and s <= now and e >= started - timedelta(minutes=10):
            best = (s, e)
    return best


def drift_for(conn, user_id, row, extended=False, now=None):
    now = now or datetime.now(timezone.utc)
    tz = user_zone(conn, user_id)
    _elapsed, planned_end, projected = timing(row, now)
    return focus_drift.detect(now, projected, _upcoming_today(conn, user_id, tz, now),
                              slot=_slot(conn, user_id, row, tz, now), planned_end=planned_end,
                              extended=extended, focus_task_id=row["task_id"], tz=tz, use_24h=settings_store.uses_24h(conn, user_id))


def _active_row(conn, user_id, data):
    row = _session(conn, user_id, whole_number(data.get("session_id")))
    if row is None:
        return None, api_error("Focus session not found.", "SESSION_NOT_FOUND", 404)
    if row["status"] != "active":
        return None, api_error("This focus session has already ended.", "SESSION_NOT_ACTIVE", 409, status=row["status"])
    return row, None


@focus_cockpit_bp.route("/heartbeat", methods=["POST"])
@require_auth
def heartbeat(user_id):
    data = json_body()
    conn = db.get_db()
    row, err = _active_row(conn, user_id, data)
    if err:
        return err
    now = datetime.now(timezone.utc)
    active = whole_number(data.get("active_seconds"))
    elapsed, _planned_end, _projected = timing(row, now)
    if active is not None:
        active = max(0, min(active, int(elapsed) + 5))
    conn.execute("UPDATE focus_sessions SET last_heartbeat_at = %s, client_active_seconds = COALESCE(%s, client_active_seconds) "
                 "WHERE id = %s AND user_id = %s AND status = 'active'",
                 (utc_text(now), active, row["id"], user_id))
    conn.commit()
    try:
        drift = drift_for(conn, user_id, row, now=now)
    except Exception:  # noqa: BLE001 - the heartbeat itself must never fail on drift
        conn.rollback()
        current_app.logger.exception("Drift check failed")
        drift = None
    return jsonify({"success": True, "session_id": row["id"], "server_elapsed_seconds": int(elapsed),
                    "session": focus.running(conn, user_id), "drift": drift})


@focus_cockpit_bp.route("/extend", methods=["POST"])
@require_auth
def extend(user_id):
    data = json_body()
    minutes = whole_number(data.get("minutes"))
    if minutes is None or not 1 <= minutes <= MAX_EXTEND:
        return api_error(f"minutes must be between 1 and {MAX_EXTEND}.", "VALIDATION_ERROR", 400)
    conn = db.get_db()
    row, err = _active_row(conn, user_id, data)
    if err:
        return err
    if not row["planned_minutes"]:
        return api_error("Flowtime sessions have no end to extend.", "NOT_TIMED", 409)
    if row["planned_minutes"] + minutes > 600:
        return api_error("A session can't run longer than 10 hours.", "VALIDATION_ERROR", 400)
    updated = conn.execute(
        f"""UPDATE focus_sessions SET planned_minutes = planned_minutes + %s, extended_minutes = extended_minutes + %s
             WHERE id = %s AND user_id = %s AND status = 'active' RETURNING {_SESSION_COLS}""",
        (minutes, minutes, row["id"], user_id),
    ).fetchone()
    conn.commit()
    if updated is None:                 # it ended in another tab since the check above
        return api_error("This focus session has already ended.", "SESSION_NOT_ACTIVE", 409)
    try:
        drift = drift_for(conn, user_id, updated, extended=minutes >= 15)
    except Exception:  # noqa: BLE001
        conn.rollback()
        current_app.logger.exception("Drift check failed")
        drift = None
    return jsonify({"success": True, "session_id": row["id"], "planned_minutes": updated["planned_minutes"],
                    "extended_minutes": updated["extended_minutes"], "drift": drift})


@focus_cockpit_bp.route("/drift", methods=["GET"])
@require_auth
def drift(user_id):
    conn = db.get_db()
    row, err = _active_row(conn, user_id, {"session_id": request.args.get("session_id")})
    if err:
        return err
    return jsonify(drift_for(conn, user_id, row, extended=request.args.get("extended") == "1"))


@focus_cockpit_bp.route("/drift/shift", methods=["POST"])
@require_auth
def drift_shift(user_id):
    import calendar_engine
    import energy
    import energy_api
    import intelligence
    import rebalance
    import rules_api
    data = json_body()
    conn = db.get_db()
    row, err = _active_row(conn, user_id, data)
    if err:
        return err
    now = datetime.now(timezone.utc)
    elapsed, _planned_end, projected = timing(row, now)
    seen = scheduling_data.blocks_seen(conn, user_id, now)
    tasks, events, existing, cfg, meta = scheduling_data.load_inputs(conn, user_id, now=now)
    if not existing:
        return api_error("There are no study blocks to shift.", "NOTHING_TO_SHIFT", 409)
    rate = intelligence.rebalance_rate_error(user_id)
    if rate:
        return api_error(rate, "RATE_LIMITED", 429)
    if energy_api.guards_today(conn, user_id, cfg.now):
        tasks = energy.only_planned(tasks, existing)
    rules, rule_warnings = rules_api.active_rules(conn, user_id)
    session_minutes = int(round((elapsed + max(0.0, (projected - now).total_seconds())) / 60))
    try:
        plan = focus_drift.plan_shift(tasks, events, existing, cfg, busy_until=projected,
                                      focus_task_id=row["task_id"], session_minutes=session_minutes, rules=rules)
    except Exception:  # noqa: BLE001
        current_app.logger.exception("Focus drift shift failed")
        return api_error("The scheduler hit an unexpected problem.", "SCHEDULER_ERROR", 500)
    payload = {"options": [plan["option"]], "best": plan["option"]["key"]}
    fsrs_scheduler.remap_review_ids(payload, meta["review_map"])
    proposal_id = intelligence._store_proposal(conn, user_id, "rebalance", dict(
        payload, source="focus_drift", session_id=row["id"], **seen))
    intelligence._consume(conn, user_id, proposal_id, "rebalance")
    try:
        summary = rebalance.apply_option(conn, user_id, plan["option"], fingerprint=seen["blocks_fingerprint"],
                                         fingerprint_since=seen["blocks_since"], now=now, verb="Shifted")
    except rebalance.StalePlanError as exc:
        conn.rollback()
        return api_error(str(exc) + " Try again.", "PLAN_STALE", 409, details=exc.details)
    conn.commit()
    if summary.pop("needs_push"):
        calendar_engine.schedule_push(user_id)
    return jsonify({"success": True, "shifted": plan["moved"], "warnings": rule_warnings + plan["warnings"],
                    "busy_until": projected.isoformat(), **summary})


# ---------------------------------------------------------------------------
# Post-session check-in
# ---------------------------------------------------------------------------

def _complete_task(conn, user_id, task_id):
    """Mark a task (and its subtasks) done, like the Planner's checkbox; spawns the next
    occurrence of a recurring task."""
    row = planner.owned_task(conn, user_id, task_id)
    if row is None or row["completed"]:
        return False
    planner.set_completed(conn, user_id, [task_id])
    planner._spawn_next_occurrence(conn, user_id, row)
    return True


def _velocity(profile, task):
    if not task or not task["estimated_minutes"]:
        return None
    info = telemetry_engine.calibrate(profile, task["estimated_minutes"], task["subject"])
    return {"multiplier": info["multiplier"], "minutes": info["minutes"], "basis": info["basis"],
            "course": telemetry_engine.course_key(task["subject"]), "samples": info["samples"]}


@focus_cockpit_bp.route("/checkin", methods=["POST"])
@require_auth
def checkin(user_id):
    data = json_body()
    outcome = str(data.get("outcome") or "").strip().lower()
    if outcome not in OUTCOMES:
        return api_error("outcome must be done, progress or followup.", "VALIDATION_ERROR", 400)
    reflection = " ".join(str(data.get("reflection") or "").split())
    if len(reflection) > REFLECTION_MAX:
        return api_error(f"Keep the reflection under {REFLECTION_MAX} characters.", "VALIDATION_ERROR", 400)
    rating = data.get("rating")
    if rating not in (None, "") and fsrs_scheduler.parse_rating(rating) is None:
        return api_error("rating must be again, hard, good or easy.", "VALIDATION_ERROR", 400)
    conn = db.get_db()
    row = _session(conn, user_id, whole_number(data.get("session_id")), lock=True)      # one check-in at a time
    if row is None:
        return api_error("Focus session not found.", "SESSION_NOT_FOUND", 404)
    if row["status"] != "completed":
        return api_error("Finish the session before checking in.", "SESSION_NOT_COMPLETED", 409)
    if row["outcome"]:
        return api_error("This session already has a check-in.", "ALREADY_CHECKED_IN", 409, outcome=row["outcome"])
    task = conn.execute(
        "SELECT id, title, subject, priority, estimated_minutes, notes, completed, calibration_opt_out FROM planner_tasks "
        "WHERE id = %s AND user_id = %s AND is_deleted = 0", (row["task_id"], user_id),
    ).fetchone() if row["task_id"] else None
    if task is None and (outcome != "progress" or rating not in (None, "")):
        return api_error("This session has no task to update.", "NO_TASK", 409)
    tz = user_zone(conn, user_id)
    before = _velocity(telemetry_engine.get_profile(conn, user_id, tz=tz), task)
    out = {"success": True, "session_id": row["id"], "outcome": outcome, "task_completed": False,
           "followup": None, "review": None}

    if outcome == "followup":
        title = str(data.get("followup_title") or "").strip() or f"Follow-up: {task['title']}"
        validated, error = planner.validate_task_input(
            {"title": title, "subject": task["subject"] or "", "priority": task["priority"] or 2,
             "estimated_minutes": 30}, user_id=user_id)
        if error:
            return api_error(error, "VALIDATION_ERROR", 400)
        fid = planner.insert_task(conn, user_id, **{
            **validated, "notes": f"Follow-up from a focus session on “{task['title']}”."})
        out["followup"] = {"id": fid, "title": validated["title"]}
    if outcome in ("done", "followup"):
        out["task_completed"] = _complete_task(conn, user_id, task["id"])

    if reflection and task is not None:
        now = datetime.now(tz)
        line = f"[Focus {now:%b} {now.day}, {clock(now, settings_store.uses_24h(conn, user_id))}] {reflection}"
        conn.execute("""UPDATE planner_tasks SET notes = CASE WHEN COALESCE(notes, '') = '' THEN %s
                                                         ELSE notes || E'\\n' || %s END,
                                 updated_at = CURRENT_TIMESTAMP
                         WHERE id = %s AND user_id = %s""", (line, line, task["id"], user_id))
    conn.execute("UPDATE focus_sessions SET outcome = %s, note = COALESCE(NULLIF(%s, ''), note) "
                 "WHERE id = %s AND user_id = %s", (outcome, reflection, row["id"], user_id))

    if rating not in (None, ""):
        unit = fsrs_scheduler.record_review(conn, user_id, task["id"], rating)
        out["review"] = {"rating": fsrs_scheduler.RATING_NAMES[fsrs_scheduler.parse_rating(rating)],
                         "interval_days": unit["interval_days"],
                         "label": fsrs_scheduler.interval_label(unit["interval_days"]),
                         "next_review_at": unit["next_review_at"]}
    conn.commit()

    try:
        after = _velocity(telemetry_engine.get_profile(conn, user_id, tz=tz), task)
        conn.commit()
    except Exception:  # noqa: BLE001
        conn.rollback()
        current_app.logger.exception("Velocity refresh after check-in failed")
        after = None
    out["velocity"] = {"before": before, "after": after}
    try:
        import achievements
        achievements.check_achievements(user_id)
    except Exception:  # noqa: BLE001
        current_app.logger.exception("Achievement evaluation failed after a focus check-in")
    return jsonify(out)

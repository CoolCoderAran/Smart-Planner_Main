"""Syllabix Intelligence v2 HTTP API.

All routes are JSON, authenticated, user-scoped and CSRF-protected (POSTs go through
app.protect_state_changes).

    GET  /api/intelligence/status
    GET  /api/intelligence/preferences          POST same (partial update)
    GET  /api/intelligence/calendars            POST /calendars/<id>  {is_hidden}
    GET  /api/intelligence/tasks/<id>/dependencies
    POST /api/intelligence/tasks/<id>/dependencies   {depends_on: [ids]}  (DAG-checked)
    POST /api/intelligence/rebalance            -> MCTS preview (stored proposal; honours the
                                                   student's active symbolic rules, rules_api.py)
    POST /api/intelligence/rebalance/apply      {proposal_id, option}
    POST /api/intelligence/ingest               multipart file=<pdf> and/or text=...
    POST /api/intelligence/ingest/apply         {proposal_id, refs?, subject?}
    GET  /api/intelligence/revisions
    GET  /api/intelligence/revisions/<id>/check?direction=undo|restore
    POST /api/intelligence/revisions/<id>/undo     {resolutions: {item_id: keep_manual|overwrite}}
    POST /api/intelligence/revisions/<id>/restore  {resolutions: {...}}

"Calendars" are this repo's calendar_connections; hiding one flips is_visible, the same flag
the calendar page uses, and hidden calendars are ignored by the scheduler.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from flask import Blueprint, current_app, jsonify, request

import calendar_engine
import config
import db
import energy_api
from api import api_error, json_body, sent_fields, truthy, whole_number
from auth import is_guest, require_auth
import mcts_scheduler
import openai_client
import planner
import rebalance
import revisions
import rules_api
import scheduling_data
import syllabus_ingest
import throttle
import trust
from task_dag import CycleError, validate_dag
from ai_metrics import Timer, log_request
from timezones import parse_day, user_zone

intelligence_bp = Blueprint("intelligence", __name__, url_prefix="/api/intelligence")

# Kind of preview: the table that keeps it, what the student calls it, and how long it can be applied.
PROPOSALS = {
    "rebalance": ("ai_proposals", "proposal", timedelta(hours=24)),
    "ingest": ("ai_proposals", "proposal", timedelta(hours=24)),
    "rescue": ("rescue_proposals", "rescue plan", timedelta(hours=6)),
}
# ai_proposals doubles as the rebalance rate-limit ledger, so rows are kept a little longer than they can be
# applied (long enough to count today's previews) and then pruned per user on write, the same way
# calendar_engine prunes sync_history.
PROPOSAL_KEEP = timedelta(hours=48)
REBALANCE_PER_MINUTE = 6
REBALANCE_PER_DAY = 150
GUEST_FILES_PER_MINUTE, GUEST_FILES_PER_DAY = 3, 20         # a crafted PDF keeps a processor busy for a while


def _push_if(user_id, needed):
    if needed:
        calendar_engine.schedule_push(user_id)


# ---------------------------------------------------------------------------
# Proposals (server-held previews)
# ---------------------------------------------------------------------------

def _store_proposal(conn, user_id, kind, payload):
    now = datetime.now(timezone.utc)
    conn.execute("DELETE FROM ai_proposals WHERE user_id = %s AND created_at < %s",
                 (user_id, now - PROPOSAL_KEEP))
    return conn.execute(
        "INSERT INTO ai_proposals (user_id, kind, payload, created_at) VALUES (%s, %s, %s, %s) RETURNING id",
        (user_id, kind, revisions.jsonb(payload), now),
    ).fetchone()["id"]


def rebalance_rate_error(user_id):
    """The optimizer is CPU-bound (up to ~0.5 s a run), so previews get their own quota. AI
    quotas (ai_request_log) are untouched: a rebalance makes no model call."""
    return throttle.quota_error("rebalances", user_id, REBALANCE_PER_MINUTE, REBALANCE_PER_DAY)


def _load_proposal(conn, user_id, proposal_id, kind):
    """``(payload, None)`` of a preview that can still be applied, else ``(None, answer)``."""
    proposal_id = whole_number(proposal_id)
    if proposal_id is None:
        return None, api_error("A valid proposal_id is required.", "INVALID_PROPOSAL", 400)
    table, name, ttl = PROPOSALS[kind]
    row = conn.execute(f"SELECT * FROM {table} WHERE id = %s AND user_id = %s", (proposal_id, user_id)).fetchone()
    if row is None or row.get("kind", kind) != kind:
        return None, api_error(f"{name.capitalize()} not found.", "PROPOSAL_NOT_FOUND", 404)
    if row["consumed_at"]:
        return None, _already_applied(kind)
    if datetime.now(timezone.utc) - row["created_at"] > ttl:
        return None, api_error(f"This {name} expired. Generate a new one.", "PROPOSAL_EXPIRED", 410)
    return row["payload"], None


def _already_applied(kind):
    return api_error(f"This {PROPOSALS[kind][1]} was already applied.", "PROPOSAL_CONSUMED", 409)


def _consume(conn, user_id, proposal_id, kind):
    """Mark consumed; returns False if another request consumed it first (race-safe)."""
    return conn.execute(
        f"UPDATE {PROPOSALS[kind][0]} SET consumed_at = now() WHERE id = %s AND user_id = %s AND consumed_at IS NULL",
        (int(proposal_id), user_id)).rowcount == 1


# ---------------------------------------------------------------------------
# Status + preferences + calendars
# ---------------------------------------------------------------------------

@intelligence_bp.route("/status", methods=["GET"])
@require_auth
def status(user_id):
    configured = openai_client.is_configured()
    return jsonify({
        "ai_configured": configured,
        "model": config.openai_model() if configured else None,
        "scheduler": {
            "engine": "mcts-uct",
            "profiles": list(mcts_scheduler.PROFILES),
            "iterations": [scheduling_data.MIN_ITERATIONS, scheduling_data.MAX_ITERATIONS],
            "time_budget_ms": [scheduling_data.MIN_BUDGET_MS, scheduling_data.MAX_BUDGET_MS],
        },
        "pdf_ingest": True,
    })


@intelligence_bp.route("/preferences", methods=["GET", "POST"])
@require_auth
def preferences(user_id):
    conn = db.get_db()
    current = scheduling_data.get_prefs(conn, user_id)
    if request.method == "GET":
        return jsonify({"preferences": current, "velocity": scheduling_data.focus_velocity(conn, user_id)})
    prefs, error = scheduling_data.validate_prefs(json_body(), current)
    if error:
        return api_error(error, "VALIDATION_ERROR", 400)
    scheduling_data.save_prefs(conn, user_id, prefs)
    conn.commit()
    return jsonify({"success": True, "preferences": prefs})


@intelligence_bp.route("/calendars", methods=["GET"])
@require_auth
def list_calendars(user_id):
    rows = db.get_db().execute(
        """SELECT c.id, c.provider, c.display_name AS name, NOT c.is_visible AS is_hidden,
                  (SELECT COUNT(*) FROM events e WHERE e.connection_id = c.id AND e.is_deleted = 0) AS events
             FROM calendar_connections c WHERE c.user_id = %s ORDER BY c.provider, c.display_name""",
        (user_id,),
    ).fetchall()
    return jsonify({"calendars": [dict(r) for r in rows]})


@intelligence_bp.route("/calendars/<int:calendar_id>", methods=["POST"])
@require_auth
def update_calendar(user_id, calendar_id):
    data = json_body()
    if "is_hidden" not in data:
        return api_error("is_hidden is required.", "VALIDATION_ERROR", 400)
    hidden = truthy(data["is_hidden"])
    if not calendar_engine.set_visibility(db.get_db(), user_id, calendar_id, not hidden):
        return api_error("Calendar not found.", "CALENDAR_NOT_FOUND", 404)
    return jsonify({"success": True, "id": calendar_id, "is_hidden": hidden})


# ---------------------------------------------------------------------------
# Dependencies
# ---------------------------------------------------------------------------

@intelligence_bp.route("/tasks/<int:task_id>/dependencies", methods=["GET", "POST"])
@require_auth
def task_dependencies(user_id, task_id):
    conn = db.get_db()
    if not planner.owned_ids(conn, user_id, [task_id]):
        return api_error("Task not found.", "TASK_NOT_FOUND", 404)

    if request.method == "GET":
        rows = conn.execute(
            """SELECT d.depends_on_task_id AS id, t.title, t.completed
                 FROM task_dependencies d JOIN planner_tasks t ON t.id = d.depends_on_task_id
                WHERE d.task_id = %s AND d.user_id = %s AND t.is_deleted = 0
                ORDER BY t.id""",
            (task_id, user_id),
        ).fetchall()
        return jsonify({"task_id": task_id, "depends_on": [dict(r) for r in rows]})

    raw = json_body().get("depends_on", [])
    if not isinstance(raw, list):
        return api_error("depends_on must be a list of task ids.", "VALIDATION_ERROR", 400)
    try:
        wanted = sorted({int(x) for x in raw})
    except (TypeError, ValueError):
        return api_error("depends_on must contain task ids.", "VALIDATION_ERROR", 400)
    if task_id in wanted:
        return api_error("A task can't depend on itself.", "CYCLE_DETECTED", 400)

    all_ids = {r["id"] for r in conn.execute(
        "SELECT id FROM planner_tasks WHERE user_id = %s AND is_deleted = 0", (user_id,)
    ).fetchall()}
    if any(w not in all_ids for w in wanted):
        return api_error("One or more prerequisite tasks were not found.", "TASK_NOT_FOUND", 404)
    edges = [(tid, needed) for tid, needed in scheduling_data.dependency_edges(conn, user_id)
             if tid != task_id and tid in all_ids and needed in all_ids]
    edges += [(task_id, w) for w in wanted]
    try:
        validate_dag(all_ids, edges)
    except CycleError as exc:
        return api_error("That would create a circular dependency.", "CYCLE_DETECTED", 400, cycle=exc.cycle)

    conn.execute("DELETE FROM task_dependencies WHERE task_id = %s AND user_id = %s", (task_id, user_id))
    planner.add_prerequisites(conn, user_id, [(task_id, w) for w in wanted])
    conn.commit()
    return jsonify({"success": True, "task_id": task_id, "depends_on": wanted})


# ---------------------------------------------------------------------------
# Rebalance (MCTS)
# ---------------------------------------------------------------------------

def _int_or_none(value, lo, hi):
    value = whole_number(value)
    return None if value is None else max(lo, min(hi, value))


@intelligence_bp.route("/rebalance", methods=["POST"])
@require_auth
def rebalance_preview(user_id):
    data = json_body()
    overrides = {
        "horizon_days": _int_or_none(data.get("horizon_days"), 1, 60),
        "iterations": _int_or_none(data.get("iterations"), scheduling_data.MIN_ITERATIONS,
                                   scheduling_data.MAX_ITERATIONS),
        "time_budget_ms": _int_or_none(data.get("time_budget_ms"), scheduling_data.MIN_BUDGET_MS,
                                       scheduling_data.MAX_BUDGET_MS),
    }
    conn = db.get_db()
    timer = Timer()
    now = datetime.now(timezone.utc)
    seen = scheduling_data.blocks_seen(conn, user_id, now)
    inputs = scheduling_data.load_inputs(conn, user_id, now=now, overrides=overrides)
    rules, rule_warnings = rules_api.active_rules(conn, user_id)
    if not inputs[0]:
        log_request(user_id, "rebalance", "empty", latency_ms=timer.ms, mcts_iterations=0)
        return jsonify({"success": True, "empty": True,
                        "message": "No open tasks need study time right now.",
                        "velocity": inputs[4]["velocity"], "preferences": inputs[4]["prefs"]})
    rate_error = rebalance_rate_error(user_id)
    if rate_error:
        return api_error(rate_error, "RATE_LIMITED", 429)
    (tasks, events, existing, cfg, meta), held = energy_api.hold(conn, user_id, inputs, rules)
    try:
        result = mcts_scheduler.optimize(tasks, events, cfg, existing_blocks=existing, rules=rules)
    except Exception:  # noqa: BLE001
        current_app.logger.exception("MCTS rebalance failed")
        log_request(user_id, "rebalance", "error", error_code="SCHEDULER_ERROR", latency_ms=timer.ms)
        return api_error("The scheduler hit an unexpected problem.", "SCHEDULER_ERROR", 500)

    for option in result.options:
        trust.explain_option(option, tasks, cfg, rules, result.symbolic)
    energy_api.add_today(result.options, held, cfg)
    payload = result.to_dict()
    import fsrs_scheduler
    fsrs_scheduler.remap_review_ids(payload, meta.get("review_map"))
    payload["warnings"] = rule_warnings + payload["warnings"]
    payload.update({
        "velocity": meta["velocity"],
        "reviews": len(meta.get("review_map") or {}),
        "timezone": meta["timezone"],
        "generated_at": now.isoformat(timespec="seconds"),
        "task_count": len(tasks),
        "existing_block_count": len(existing),
    })
    proposal_id = _store_proposal(conn, user_id, "rebalance", {**payload, **seen})
    conn.commit()
    log_request(user_id, "rebalance", "ok", latency_ms=timer.ms,
                mcts_iterations=result.iterations, reward_score=result.reward)
    payload.update(proposal_id=proposal_id, preferences=meta["prefs"], success=True)
    return jsonify(payload)


@intelligence_bp.route("/rebalance/apply", methods=["POST"])
@require_auth
def rebalance_apply(user_id):
    data = json_body()
    conn = db.get_db()
    payload, err = _load_proposal(conn, user_id, data.get("proposal_id"), "rebalance")
    if err:
        return err
    key = str(data.get("option") or payload.get("best") or "recommended")
    option = next((o for o in payload.get("options", []) if o["key"] == key), None)
    if option is None:
        return api_error("Unknown schedule option.", "INVALID_OPTION", 400)
    timer = Timer()
    if not _consume(conn, user_id, data["proposal_id"], "rebalance"):
        return _already_applied("rebalance")
    try:
        summary = rebalance.apply_option(conn, user_id, option,
                                         fingerprint=payload.get("blocks_fingerprint"),
                                         fingerprint_since=payload.get("blocks_since"))
    except rebalance.StalePlanError as exc:
        conn.rollback()
        log_request(user_id, "rebalance_apply", "stale", error_code="PLAN_STALE", latency_ms=timer.ms)
        return api_error(str(exc) + " Re-run Rebalance to get a fresh plan.", "PLAN_STALE", 409,
                         details=exc.details)
    conn.commit()
    _push_if(user_id, summary.pop("needs_push"))
    log_request(user_id, "rebalance_apply", "ok", latency_ms=timer.ms, reward_score=option.get("reward"))
    return jsonify({"success": True, **summary})


# ---------------------------------------------------------------------------
# Syllabus ingest
# ---------------------------------------------------------------------------

@intelligence_bp.route("/ingest", methods=["POST"])
@require_auth
def ingest_preview(user_id):
    import ai  # local import keeps blueprint modules independent at import time

    if not openai_client.is_configured():
        return api_error(
            "Syllabus import needs Syllabix AI, and the AI service isn't set up on this server (OPENAI_API_KEY).",
            "AI_NOT_CONFIGURED", 503, ai_configured=False,
        )
    conn = db.get_db()
    data = sent_fields()
    text = str(data.get("text") or "").strip()
    upload = request.files.get("file") if request.files else None

    if upload and upload.filename and is_guest():
        rate_error = throttle.quota_error("syllabus files", user_id, GUEST_FILES_PER_MINUTE, GUEST_FILES_PER_DAY)
        if rate_error:
            return api_error(rate_error, "RATE_LIMITED", 429)
    try:
        if upload and upload.filename:
            pdf_text = syllabus_ingest.extract_pdf_text(upload.read(syllabus_ingest.MAX_PDF_BYTES + 1))
            text = (pdf_text + ("\n\n" + text if text else "")).strip()
    except syllabus_ingest.IngestInputError as exc:
        return api_error(str(exc), "INVALID_PDF", 400)
    if len(text) < 20:
        return api_error("Paste the syllabus text or upload a PDF.", "SOURCE_REQUIRED", 400)

    prefs = scheduling_data.get_prefs(conn, user_id)
    semester_raw = data.get("semester_start_date") or prefs.get("semester_start_date")
    try:
        semester_start = parse_day(semester_raw) if semester_raw else None
    except ValueError:
        return api_error("semester_start_date must be YYYY-MM-DD.", "VALIDATION_ERROR", 400)
    # A semester start typed here becomes the saved default, but only once the import worked.
    remember_semester = bool(semester_start and data.get("semester_start_date")
                             and not prefs.get("semester_start_date"))

    allowed, rate_error = ai.check_rate_limit(user_id)
    if not allowed:
        return api_error(rate_error, "RATE_LIMITED", 429)

    tz = user_zone(conn, user_id)
    anchor = datetime.now(tz).date()
    db.release_db()     # nothing pending; don't pin a pool connection for the model call
    timer = Timer()
    try:
        result = syllabus_ingest.extract_with_ai(text, anchor, str(tz), semester_start)
    except openai_client.AIRefusal as exc:
        log_request(user_id, "ingest", "refused", model=config.openai_model(),
                    latency_ms=timer.ms, usage=exc.usage)
        return api_error(exc.refusal, "AI_REFUSED", 422, refused=True)
    except openai_client.AIError as exc:
        log_request(user_id, "ingest", "error", model=config.openai_model(),
                    error_code=exc.code, latency_ms=timer.ms)
        return api_error(exc.message, exc.code, exc.status, retryable=exc.retryable)

    conn = db.get_db()
    preview = syllabus_ingest.normalize_extraction(result.parsed, anchor, semester_start)
    preview["source_chars"] = len(text)
    if remember_semester:
        prefs["semester_start_date"] = semester_start.isoformat()
        scheduling_data.save_prefs(conn, user_id, prefs)
    proposal_id = _store_proposal(conn, user_id, "ingest", preview)
    conn.commit()
    log_request(user_id, "ingest", "ok", model=result.model, latency_ms=timer.ms, usage=result.usage)
    return jsonify({"success": True, "proposal_id": proposal_id, **preview})


@intelligence_bp.route("/ingest/apply", methods=["POST"])
@require_auth
def ingest_apply(user_id):
    data = json_body()
    conn = db.get_db()
    preview, err = _load_proposal(conn, user_id, data.get("proposal_id"), "ingest")
    if err:
        return err
    refs = data.get("refs")
    if refs is not None and not isinstance(refs, list):
        return api_error("refs must be a list.", "VALIDATION_ERROR", 400)
    selected = None if refs is None else {str(r) for r in refs}
    if selected is not None:
        # Keep the DAG closed: pull in prerequisites of selected items.
        by_ref = {it["ref"]: it for it in preview["items"]}
        stack = list(selected)
        while stack:
            for dep in by_ref.get(stack.pop(), {}).get("depends_on", []):
                if dep not in selected:
                    selected.add(dep)
                    stack.append(dep)
    db.lock_user_schedule(conn, user_id)
    if not _consume(conn, user_id, data["proposal_id"], "ingest"):
        return _already_applied("ingest")
    summary = syllabus_ingest.apply_ingest(conn, user_id, preview, selected, data.get("subject"))
    conn.commit()
    return jsonify({"success": True, **summary}), 201


# ---------------------------------------------------------------------------
# Revisions
# ---------------------------------------------------------------------------

@intelligence_bp.route("/revisions", methods=["GET"])
@require_auth
def list_revisions(user_id):
    return jsonify({"revisions": revisions.list_revisions(db.get_db(), user_id)})


@intelligence_bp.route("/revisions/<int:revision_id>/check", methods=["GET"])
@require_auth
def check_revision(user_id, revision_id):
    direction = request.args.get("direction", "undo")
    if direction not in ("undo", "restore"):
        return api_error("direction must be undo or restore.", "VALIDATION_ERROR", 400)
    try:
        _rev, steps, conflicts = revisions.plan_revert(db.get_db(), user_id, revision_id, direction)
    except LookupError:
        return api_error("Revision not found.", "REVISION_NOT_FOUND", 404)
    return jsonify({
        "revision_id": revision_id,
        "direction": direction,
        "changes": len([s for s in steps if not s.get("noop")]),
        "conflicts": [revisions.public_conflict(c) for c in conflicts],
    })


def _revert(user_id, revision_id, direction):
    resolutions = json_body().get("resolutions") or {}
    if not isinstance(resolutions, dict):
        return api_error("resolutions must be an object.", "VALIDATION_ERROR", 400)
    conn = db.get_db()
    db.lock_user_schedule(conn, user_id)
    try:
        result = revisions.revert(conn, user_id, revision_id, direction, resolutions)
    except LookupError:
        return api_error("Revision not found.", "REVISION_NOT_FOUND", 404)
    except revisions.ConflictError as exc:
        conn.rollback()
        return api_error(
            "Some items were edited after the AI change. Choose what to keep.",
            "REVISION_CONFLICT", 409, conflicts=exc.conflicts,
        )
    conn.commit()
    _push_if(user_id, result.pop("needs_push"))
    return jsonify({"success": True, **result})


@intelligence_bp.route("/revisions/<int:revision_id>/undo", methods=["POST"])
@require_auth
def undo_revision(user_id, revision_id):
    return _revert(user_id, revision_id, "undo")


@intelligence_bp.route("/revisions/<int:revision_id>/restore", methods=["POST"])
@require_auth
def restore_revision(user_id, revision_id):
    return _revert(user_id, revision_id, "restore")

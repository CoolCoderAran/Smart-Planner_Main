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
    GET  /api/intelligence/metrics

"Calendars" are this repo's calendar_connections; hiding one flips is_visible, the same flag
the calendar page uses, and hidden calendars are ignored by the scheduler.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from flask import Blueprint, current_app, jsonify, request

import calendar_engine
import db
from auth import require_auth
import mcts_scheduler
import openai_client
import rebalance
import revisions
import rules_api
import scheduling_data
import syllabus_ingest
from task_dag import CycleError, validate_dag
from ai_metrics import Timer, log_request

intelligence_bp = Blueprint("intelligence", __name__, url_prefix="/api/intelligence")

PROPOSAL_TTL = timedelta(hours=24)
# ai_proposals doubles as the rebalance rate-limit ledger, so rows are kept a little past the
# TTL (long enough to count today's previews) and then pruned per user on write, the same way
# calendar_engine prunes sync_history.
PROPOSAL_KEEP = timedelta(hours=48)
REBALANCE_PER_MINUTE = 6
REBALANCE_PER_DAY = 150


def api_error(message, code, status, **extra):
    body = {"error": message, "code": code}
    body.update(extra)
    return jsonify(body), status


def _json():
    return request.get_json(silent=True) or {}


def _now():
    return datetime.now(timezone.utc)


def _push_if(user_id, needed):
    if needed:
        calendar_engine.schedule_push(user_id)


# ---------------------------------------------------------------------------
# Proposals (server-held previews)
# ---------------------------------------------------------------------------

def _store_proposal(conn, user_id, kind, payload):
    now = _now()
    conn.execute("DELETE FROM ai_proposals WHERE user_id = %s AND created_at < %s",
                 (user_id, now - PROPOSAL_KEEP))
    return conn.execute(
        "INSERT INTO ai_proposals (user_id, kind, payload, created_at) VALUES (%s, %s, %s, %s) RETURNING id",
        (user_id, kind, revisions.jsonb(payload), now),
    ).fetchone()["id"]


def _rebalance_rate_error(conn, user_id):
    """The optimizer is CPU-bound (up to ~0.5 s a run), so previews get their own quota. AI
    quotas (ai_request_log) are untouched: a rebalance makes no model call."""
    now = _now()
    counts = conn.execute(
        """SELECT COUNT(*) FILTER (WHERE created_at >= %s) AS recent, COUNT(*) AS daily
             FROM ai_proposals WHERE user_id = %s AND kind = 'rebalance' AND created_at >= %s""",
        (now - timedelta(minutes=1), user_id, now - timedelta(days=1)),
    ).fetchone()
    if counts["daily"] >= REBALANCE_PER_DAY:
        return "You've rebalanced a lot today. Try again tomorrow."
    if counts["recent"] >= REBALANCE_PER_MINUTE:
        return "Too many rebalances in a short period. Please wait a moment and try again."
    return None


def _load_proposal(conn, user_id, proposal_id, kind):
    try:
        proposal_id = int(proposal_id)
    except (TypeError, ValueError):
        return None, api_error("A valid proposal_id is required.", "INVALID_PROPOSAL", 400)
    row = conn.execute(
        """SELECT id, payload, created_at, consumed_at FROM ai_proposals
            WHERE id = %s AND user_id = %s AND kind = %s""",
        (proposal_id, user_id, kind),
    ).fetchone()
    if row is None:
        return None, api_error("Proposal not found.", "PROPOSAL_NOT_FOUND", 404)
    if row["consumed_at"]:
        return None, api_error("This proposal was already applied.", "PROPOSAL_CONSUMED", 409)
    if _now() - row["created_at"] > PROPOSAL_TTL:
        return None, api_error("This proposal expired. Generate a new one.", "PROPOSAL_EXPIRED", 410)
    return revisions.load_json(row["payload"]), None


def _consume(conn, user_id, proposal_id):
    """Mark consumed; returns False if another request consumed it first (race-safe)."""
    row = conn.execute(
        "UPDATE ai_proposals SET consumed_at = %s WHERE id = %s AND user_id = %s AND consumed_at IS NULL "
        "RETURNING id",
        (_now(), int(proposal_id), user_id),
    ).fetchone()
    return row is not None


# ---------------------------------------------------------------------------
# Status + preferences + calendars
# ---------------------------------------------------------------------------

def _pdf_supported():
    try:
        import pypdf  # noqa: F401
        return True
    except ImportError:
        return False


@intelligence_bp.route("/status", methods=["GET"])
@require_auth
def status(user_id):
    configured = openai_client.is_configured()
    return jsonify({
        "ai_configured": configured,
        "model": openai_client.model_name() if configured else None,
        "scheduler": {
            "engine": "mcts-uct",
            "profiles": list(mcts_scheduler.PROFILES),
            "iterations": [scheduling_data.MIN_ITERATIONS, scheduling_data.MAX_ITERATIONS],
            "time_budget_ms": [scheduling_data.MIN_BUDGET_MS, scheduling_data.MAX_BUDGET_MS],
        },
        "pdf_ingest": _pdf_supported(),
    })


@intelligence_bp.route("/preferences", methods=["GET", "POST"])
@require_auth
def preferences(user_id):
    conn = db.get_db()
    current = scheduling_data.get_prefs(conn, user_id)
    if request.method == "GET":
        return jsonify({"preferences": current, "velocity": scheduling_data.focus_velocity(conn, user_id)})
    prefs, error = scheduling_data.validate_prefs(_json(), current)
    if error:
        return api_error(error, "VALIDATION_ERROR", 400)
    error = scheduling_data.save_prefs(conn, user_id, prefs)
    if error:
        conn.rollback()
        return api_error(error, "VALIDATION_ERROR", 400)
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
    data = _json()
    if "is_hidden" not in data:
        return api_error("is_hidden is required.", "VALIDATION_ERROR", 400)
    hidden = data.get("is_hidden") in (True, 1, "1", "true")
    conn = db.get_db()
    if not calendar_engine.set_visibility(conn, user_id, calendar_id, not hidden):
        return api_error("Calendar not found.", "CALENDAR_NOT_FOUND", 404)
    conn.commit()
    return jsonify({"success": True, "id": calendar_id, "is_hidden": hidden})


# ---------------------------------------------------------------------------
# Dependencies
# ---------------------------------------------------------------------------

@intelligence_bp.route("/tasks/<int:task_id>/dependencies", methods=["GET", "POST"])
@require_auth
def task_dependencies(user_id, task_id):
    conn = db.get_db()
    owned = conn.execute(
        "SELECT id FROM planner_tasks WHERE id = %s AND user_id = %s AND is_deleted = 0", (task_id, user_id)
    ).fetchone()
    if not owned:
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

    raw = _json().get("depends_on", [])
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
    edges = [
        (r["task_id"], r["depends_on_task_id"])
        for r in conn.execute(
            "SELECT task_id, depends_on_task_id FROM task_dependencies WHERE user_id = %s", (user_id,)
        ).fetchall()
        if r["task_id"] != task_id and r["task_id"] in all_ids and r["depends_on_task_id"] in all_ids
    ]
    edges += [(task_id, w) for w in wanted]
    try:
        validate_dag(all_ids, edges)
    except CycleError as exc:
        return api_error("That would create a circular dependency.", "CYCLE_DETECTED", 400, cycle=exc.cycle)

    conn.execute("DELETE FROM task_dependencies WHERE task_id = %s AND user_id = %s", (task_id, user_id))
    for w in wanted:
        conn.execute(
            "INSERT INTO task_dependencies (user_id, task_id, depends_on_task_id) VALUES (%s, %s, %s)",
            (user_id, task_id, w),
        )
    conn.commit()
    return jsonify({"success": True, "task_id": task_id, "depends_on": wanted})


# ---------------------------------------------------------------------------
# Rebalance (MCTS)
# ---------------------------------------------------------------------------

def _int_or_none(value, lo, hi):
    if value in (None, ""):
        return None
    try:
        value = int(value)
    except (TypeError, ValueError):
        return None
    return max(lo, min(hi, value))


@intelligence_bp.route("/rebalance", methods=["POST"])
@require_auth
def rebalance_preview(user_id):
    data = _json()
    overrides = {
        "horizon_days": _int_or_none(data.get("horizon_days"), 1, 60),
        "iterations": _int_or_none(data.get("iterations"), scheduling_data.MIN_ITERATIONS,
                                   scheduling_data.MAX_ITERATIONS),
        "time_budget_ms": _int_or_none(data.get("time_budget_ms"), scheduling_data.MIN_BUDGET_MS,
                                       scheduling_data.MAX_BUDGET_MS),
    }
    conn = db.get_db()
    rate_error = _rebalance_rate_error(conn, user_id)
    if rate_error:
        return api_error(rate_error, "RATE_LIMITED", 429)
    timer = Timer()
    now = _now()
    tasks, events, existing, cfg, meta = scheduling_data.load_inputs(conn, user_id, now=now, overrides=overrides)
    rules, rule_warnings = rules_api.active_rules(conn, user_id)
    if not tasks:
        log_request(user_id, "rebalance", "empty", latency_ms=timer.ms, mcts_iterations=0)
        return jsonify({"success": True, "empty": True,
                        "message": "No open tasks need study time right now.",
                        "velocity": meta["velocity"], "preferences": meta["prefs"]})
    try:
        result = mcts_scheduler.optimize(tasks, events, cfg, existing_blocks=existing, rules=rules)
    except Exception:  # noqa: BLE001
        current_app.logger.exception("MCTS rebalance failed")
        log_request(user_id, "rebalance", "error", error_code="SCHEDULER_ERROR", latency_ms=timer.ms)
        return api_error("The scheduler hit an unexpected problem.", "SCHEDULER_ERROR", 500)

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
    since = scheduling_data.utc_text(now)
    stored = dict(payload, blocks_since=since,
                  blocks_fingerprint=scheduling_data.blocks_fingerprint(
                      scheduling_data.study_blocks_since(conn, user_id, since)))
    proposal_id = _store_proposal(conn, user_id, "rebalance", stored)
    conn.commit()
    log_request(user_id, "rebalance", "ok", latency_ms=timer.ms,
                mcts_iterations=result.iterations, reward_score=result.reward)
    payload.update(proposal_id=proposal_id, preferences=meta["prefs"], success=True)
    return jsonify(payload)


@intelligence_bp.route("/rebalance/apply", methods=["POST"])
@require_auth
def rebalance_apply(user_id):
    data = _json()
    conn = db.get_db()
    payload, err = _load_proposal(conn, user_id, data.get("proposal_id"), "rebalance")
    if err:
        return err
    key = str(data.get("option") or payload.get("best") or "recommended")
    option = next((o for o in payload.get("options", []) if o["key"] == key), None)
    if option is None:
        return api_error("Unknown schedule option.", "INVALID_OPTION", 400)
    timer = Timer()
    if not _consume(conn, user_id, data.get("proposal_id")):
        return api_error("This proposal was already applied.", "PROPOSAL_CONSUMED", 409)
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
    data = _json() if request.is_json else request.form
    text = str(data.get("text") or "").strip()
    upload = request.files.get("file") if request.files else None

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
        semester_start = date.fromisoformat(str(semester_raw)) if semester_raw else None
    except ValueError:
        return api_error("semester_start_date must be YYYY-MM-DD.", "VALIDATION_ERROR", 400)
    # A semester start typed here becomes the saved default, but only once the import worked.
    remember_semester = bool(semester_start and data.get("semester_start_date")
                             and not prefs.get("semester_start_date"))

    allowed, rate_error = ai.check_rate_limit(user_id)
    if not allowed:
        return api_error(rate_error, "RATE_LIMITED", 429)

    tz = scheduling_data.user_tz(conn, user_id)
    anchor = datetime.now(tz).date()
    db.release_db()     # nothing pending; don't pin a pool connection for the model call
    timer = Timer()
    try:
        result = syllabus_ingest.extract_with_ai(text, anchor, str(tz), semester_start)
    except openai_client.AIRefusal as exc:
        log_request(user_id, "ingest", "refused", model=openai_client.model_name(),
                    latency_ms=timer.ms, usage=exc.usage)
        return api_error(exc.refusal, "AI_REFUSED", 422, refused=True)
    except openai_client.AIError as exc:
        log_request(user_id, "ingest", "error", model=openai_client.model_name(),
                    error_code=exc.code, latency_ms=timer.ms)
        return api_error(exc.message, exc.code, exc.status, retryable=exc.retryable)

    conn = db.get_db()
    preview = syllabus_ingest.normalize_extraction(result.parsed, anchor, semester_start)
    preview["source_chars"] = len(text)
    if remember_semester:
        prefs["semester_start_date"] = semester_start.isoformat()
        if scheduling_data.save_prefs(conn, user_id, prefs) is not None:
            conn.rollback()     # preference not saved; the preview below still is
    proposal_id = _store_proposal(conn, user_id, "ingest", preview)
    conn.commit()
    log_request(user_id, "ingest", "ok", model=result.model, latency_ms=timer.ms, usage=result.usage)
    return jsonify({"success": True, "proposal_id": proposal_id, **preview})


@intelligence_bp.route("/ingest/apply", methods=["POST"])
@require_auth
def ingest_apply(user_id):
    data = _json()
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
    if not _consume(conn, user_id, data.get("proposal_id")):
        return api_error("This proposal was already applied.", "PROPOSAL_CONSUMED", 409)
    try:
        summary = syllabus_ingest.apply_ingest(conn, user_id, preview, selected, data.get("subject"))
    except CycleError as exc:
        conn.rollback()
        return api_error("The imported items contain a circular dependency.", "CYCLE_DETECTED", 400,
                         cycle=exc.cycle)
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
    resolutions = _json().get("resolutions") or {}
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


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------

@intelligence_bp.route("/metrics", methods=["GET"])
@require_auth
def metrics(user_id):
    rows = db.get_db().execute(
        """SELECT endpoint, model, status, error_code, latency_ms, total_tokens,
                  mcts_iterations, reward_score, created_at
             FROM ai_request_metrics WHERE user_id = %s
            ORDER BY id DESC LIMIT 50""",
        (user_id,),
    ).fetchall()
    return jsonify({"metrics": revisions.to_jsonable([dict(r) for r in rows])})

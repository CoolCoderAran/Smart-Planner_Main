"""Cognitive Engine v3 HTTP API (JSON, authenticated, user-scoped, CSRF-protected POSTs).

    GET  /api/telemetry/profile             velocity multipliers, 24 h energy curve, sustainable load,
                                            calibrated durations for open tasks (?task_id= for one)
    POST /api/telemetry/override            {task_id, use_my_estimate: bool}  one-click override
    GET  /api/fsrs/units                    memory units with live retrievability
    POST /api/fsrs/units                    {task_id, enabled, desired_retention?}
    POST /api/fsrs/review                   {task_id, rating: again|hard|good|easy|1-4}
    GET  /api/risk/summary                  14-day forecast (?compact=1 for the Dashboard panel)
    POST /api/rescue/propose                three Rescue plans (Minimal Churn / Protected / Sprint)
    POST /api/rescue/apply                  {proposal_id, plan}  -> revision log (undoable)
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from flask import Blueprint, current_app, jsonify, request

import calendar_engine
import crisis_recovery
import db
import fsrs_scheduler
import rebalance
import revisions
import rules_api
import scheduling_data
import telemetry_engine
from ai_metrics import Timer, log_request
from auth import require_auth

cognitive_bp = Blueprint("cognitive", __name__, url_prefix="/api")

RISK_HORIZON_DAYS = 14
RISK_KEEP = 20
RESCUE_TTL = timedelta(hours=6)
RESCUE_PER_MINUTE = 4
RESCUE_PER_DAY = 60


def api_error(message, code, status, **extra):
    return jsonify({"error": message, "code": code, **extra}), status


def _json():
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def _owned_task(conn, user_id, task_id):
    try:
        task_id = int(task_id)
    except (TypeError, ValueError):
        return None
    return conn.execute(
        "SELECT id, title, subject, estimated_minutes, calibration_opt_out, completed FROM planner_tasks "
        "WHERE id = %s AND user_id = %s AND is_deleted = 0", (task_id, user_id),
    ).fetchone()


def calibration_for(profile, row):
    info = telemetry_engine.calibrate(profile, row["estimated_minutes"], row["subject"])
    info["opt_out"] = bool(row["calibration_opt_out"])
    info["estimate"] = row["estimated_minutes"]
    if info["opt_out"]:
        info["applied_minutes"] = row["estimated_minutes"]
    else:
        info["applied_minutes"] = info["minutes"]
    return info


# ---------------------------------------------------------------------------
# Telemetry
# ---------------------------------------------------------------------------

@cognitive_bp.route("/telemetry/profile", methods=["GET"])
@require_auth
def telemetry_profile(user_id):
    conn = db.get_db()
    tz = scheduling_data.user_tz(conn, user_id)
    profile = telemetry_engine.get_profile(conn, user_id, tz=tz, refresh=request.args.get("refresh") == "1")
    conn.commit()
    out = telemetry_engine.profile_to_dict(profile)
    task_id = request.args.get("task_id")
    rows = [_owned_task(conn, user_id, task_id)] if task_id else conn.execute(
        """SELECT id, title, subject, estimated_minutes, calibration_opt_out, completed FROM planner_tasks
            WHERE user_id = %s AND is_deleted = 0 AND completed = 0 ORDER BY id DESC LIMIT 200""",
        (user_id,),
    ).fetchall()
    if task_id and rows[0] is None:
        return api_error("Task not found.", "TASK_NOT_FOUND", 404)
    out["calibrations"] = [{"task_id": r["id"], "title": r["title"], **calibration_for(profile, r)} for r in rows]
    return jsonify(out)


@cognitive_bp.route("/telemetry/override", methods=["POST"])
@require_auth
def telemetry_override(user_id):
    data = _json()
    conn = db.get_db()
    row = _owned_task(conn, user_id, data.get("task_id"))
    if row is None:
        return api_error("Task not found.", "TASK_NOT_FOUND", 404)
    opt_out = data.get("use_my_estimate") in (True, 1, "1", "true")
    conn.execute("UPDATE planner_tasks SET calibration_opt_out = %s, updated_at = CURRENT_TIMESTAMP "
                 "WHERE id = %s AND user_id = %s", (opt_out, row["id"], user_id))
    profile = telemetry_engine.get_profile(conn, user_id, tz=scheduling_data.user_tz(conn, user_id))
    conn.commit()
    return jsonify({"success": True, "task_id": row["id"],
                    "calibration": calibration_for(profile, dict(row, calibration_opt_out=opt_out))})


# ---------------------------------------------------------------------------
# FSRS
# ---------------------------------------------------------------------------

@cognitive_bp.route("/fsrs/units", methods=["GET", "POST"])
@require_auth
def fsrs_units(user_id):
    conn = db.get_db()
    if request.method == "GET":
        return jsonify({"units": [fsrs_scheduler.state_to_dict(r) for r in fsrs_scheduler.list_states(conn, user_id)]})
    data = _json()
    row = _owned_task(conn, user_id, data.get("task_id"))
    if row is None:
        return api_error("Task not found.", "TASK_NOT_FOUND", 404)
    if data.get("enabled", True) in (False, 0, "0", "false"):
        fsrs_scheduler.disable_unit(conn, user_id, row["id"])
        conn.commit()
        return jsonify({"success": True, "task_id": row["id"], "unit": None})
    try:
        retention = float(data.get("desired_retention", fsrs_scheduler.DEFAULT_RETENTION))
    except (TypeError, ValueError):
        return api_error("desired_retention must be a number between 0.7 and 0.99.", "VALIDATION_ERROR", 400)
    if not 0.7 <= retention <= 0.99:
        return api_error("desired_retention must be between 0.7 and 0.99.", "VALIDATION_ERROR", 400)
    state = fsrs_scheduler.enable_unit(conn, user_id, row["id"], retention)
    conn.commit()
    return jsonify({"success": True, "task_id": row["id"], "unit": fsrs_scheduler.state_to_dict(state)})


@cognitive_bp.route("/fsrs/review", methods=["POST"])
@require_auth
def fsrs_review(user_id):
    data = _json()
    conn = db.get_db()
    row = _owned_task(conn, user_id, data.get("task_id"))
    if row is None:
        return api_error("Task not found.", "TASK_NOT_FOUND", 404)
    if fsrs_scheduler.parse_rating(data.get("rating")) is None:
        return api_error("rating must be again, hard, good or easy.", "VALIDATION_ERROR", 400)
    unit = fsrs_scheduler.record_review(conn, user_id, row["id"], data.get("rating"))
    conn.commit()
    days = unit["interval_days"]
    when = f"{round(days * 24)} h" if days < 1 else f"{days:.0f} day{'s' if round(days) != 1 else ''}"
    return jsonify({"success": True, "unit": unit,
                    "message": f"Next review in {when}: Rebalance Week will place it before retention drops "
                               f"below {round(unit['desired_retention'] * 100)}%."})


# ---------------------------------------------------------------------------
# Risk
# ---------------------------------------------------------------------------

def _inputs(conn, user_id, horizon=RISK_HORIZON_DAYS):
    return scheduling_data.load_inputs(conn, user_id, overrides={"horizon_days": horizon})


def _planned_by_day(existing, tz):
    out = {}
    for _tid, s, e in existing:
        d = s.astimezone(tz).date().isoformat()
        out[d] = out.get(d, 0) + int((e - s).total_seconds() // 60)
    return out


def risk_summary_for(conn, user_id):
    """Cached forecast: recomputed only when the inputs' fingerprint changes."""
    tasks, events, existing, cfg, meta = _inputs(conn, user_id)
    sustainable = meta.get("sustainable_daily_minutes")
    fp = crisis_recovery.fingerprint(tasks, events, existing, cfg, sustainable)
    cached = conn.execute(
        "SELECT risk_payload_json, computed_at FROM risk_snapshots WHERE user_id = %s AND fingerprint = %s "
        "ORDER BY computed_at DESC LIMIT 1", (user_id, fp),
    ).fetchone()
    if cached:
        payload = revisions.load_json(cached["risk_payload_json"])
        payload["cached"] = True
        return payload
    payload = crisis_recovery.forecast(tasks, events, cfg, sustainable_minutes=sustainable,
                                       planned_by_day=_planned_by_day(existing, cfg.tz) if existing else None)
    for x in payload["deadlines"]:
        x["task_id"] = (meta.get("review_map") or {}).get(x["task_id"], {}).get("task_id", x["task_id"])
    payload["computed_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    payload["velocity_cv"] = cfg.velocity_cv
    conn.execute("INSERT INTO risk_snapshots (user_id, fingerprint, risk_payload_json) VALUES (%s, %s, %s)",
                 (user_id, fp, revisions.jsonb(payload)))
    conn.execute("""DELETE FROM risk_snapshots WHERE user_id = %s AND id NOT IN
                        (SELECT id FROM risk_snapshots WHERE user_id = %s ORDER BY computed_at DESC, id DESC LIMIT %s)""",
                 (user_id, user_id, RISK_KEEP))
    conn.commit()
    payload["cached"] = False
    return payload


@cognitive_bp.route("/risk/summary", methods=["GET"])
@require_auth
def risk_summary(user_id):
    conn = db.get_db()
    timer = Timer()
    try:
        payload = risk_summary_for(conn, user_id)
    except Exception:  # noqa: BLE001
        conn.rollback()
        current_app.logger.exception("Risk forecast failed")
        return api_error("Couldn't compute the risk forecast.", "RISK_ERROR", 500)
    if not payload.get("cached"):
        log_request(user_id, "risk_summary", "ok", latency_ms=timer.ms)
    return jsonify(crisis_recovery.compact(payload) if request.args.get("compact") == "1" else payload)


# ---------------------------------------------------------------------------
# Rescue
# ---------------------------------------------------------------------------

def _rescue_rate_error(conn, user_id):
    counts = conn.execute(
        """SELECT COUNT(*) FILTER (WHERE created_at >= now() - interval '1 minute') AS recent, COUNT(*) AS daily
             FROM rescue_proposals WHERE user_id = %s AND created_at >= now() - interval '1 day'""",
        (user_id,),
    ).fetchone()
    if counts["daily"] >= RESCUE_PER_DAY:
        return "You've asked for a lot of rescue plans today. Try again tomorrow."
    if counts["recent"] >= RESCUE_PER_MINUTE:
        return "Too many rescue plans in a short period. Please wait a moment."
    return None


@cognitive_bp.route("/rescue/propose", methods=["POST"])
@require_auth
def rescue_propose(user_id):
    import fsrs_scheduler as fsrs
    conn = db.get_db()
    rate = _rescue_rate_error(conn, user_id)
    if rate:
        return api_error(rate, "RATE_LIMITED", 429)
    timer = Timer()
    now = datetime.now(timezone.utc)
    tasks, events, existing, cfg, meta = _inputs(conn, user_id, horizon=7)
    if not tasks:
        return jsonify({"success": True, "empty": True, "message": "Nothing to rescue: no open tasks need study time."})
    bindings, rule_warnings = rules_api.active_rules(conn, user_id)
    risk = risk_summary_for(conn, user_id)
    try:
        plans = crisis_recovery.propose(tasks, events, cfg, existing=existing, rules=bindings,
                                        sustainable_minutes=meta.get("sustainable_daily_minutes"))
    except Exception:  # noqa: BLE001
        current_app.logger.exception("Rescue planning failed")
        return api_error("The scheduler hit an unexpected problem.", "SCHEDULER_ERROR", 500)
    for p in plans:
        fsrs.remap_review_ids({"options": [p["option"]]}, meta.get("review_map"))
    since = scheduling_data.utc_text(now)
    stored = {"plans": plans, "blocks_since": since,
              "blocks_fingerprint": scheduling_data.blocks_fingerprint(scheduling_data.study_blocks_since(conn, user_id, since))}
    proposal_id = conn.execute("INSERT INTO rescue_proposals (user_id, payload) VALUES (%s, %s) RETURNING id",
                               (user_id, revisions.jsonb(stored))).fetchone()["id"]
    conn.execute("DELETE FROM rescue_proposals WHERE user_id = %s AND created_at < now() - interval '2 days'", (user_id,))
    conn.commit()
    log_request(user_id, "rescue_propose", "ok", latency_ms=timer.ms)
    return jsonify({"success": True, "proposal_id": proposal_id, "plans": plans, "risk": crisis_recovery.compact(risk),
                    "warnings": rule_warnings})


@cognitive_bp.route("/rescue/apply", methods=["POST"])
@require_auth
def rescue_apply(user_id):
    data = _json()
    conn = db.get_db()
    try:
        proposal_id = int(data.get("proposal_id"))
    except (TypeError, ValueError):
        return api_error("A valid proposal_id is required.", "INVALID_PROPOSAL", 400)
    row = conn.execute("SELECT payload, created_at, consumed_at FROM rescue_proposals WHERE id = %s AND user_id = %s",
                       (proposal_id, user_id)).fetchone()
    if row is None:
        return api_error("Rescue plan not found.", "PROPOSAL_NOT_FOUND", 404)
    if row["consumed_at"]:
        return api_error("This rescue plan was already applied.", "PROPOSAL_CONSUMED", 409)
    if datetime.now(timezone.utc) - row["created_at"] > RESCUE_TTL:
        return api_error("This rescue plan expired. Generate a new one.", "PROPOSAL_EXPIRED", 410)
    payload = revisions.load_json(row["payload"])
    plan = next((p for p in payload["plans"] if p["key"] == data.get("plan")), None)
    if plan is None:
        return api_error("Pick one of the three plans.", "INVALID_OPTION", 400)
    if conn.execute("UPDATE rescue_proposals SET consumed_at = now() WHERE id = %s AND consumed_at IS NULL RETURNING id",
                    (proposal_id,)).fetchone() is None:
        return api_error("This rescue plan was already applied.", "PROPOSAL_CONSUMED", 409)
    try:
        summary = rebalance.apply_option(conn, user_id, dict(plan["option"], label=plan["label"]),
                                         fingerprint=payload.get("blocks_fingerprint"),
                                         fingerprint_since=payload.get("blocks_since"),
                                         kind="rescue", verb="Rescued")
    except rebalance.StalePlanError as exc:
        conn.rollback()
        return api_error(str(exc) + " Generate a fresh rescue plan.", "PLAN_STALE", 409, details=exc.details)
    conn.commit()
    if summary.pop("needs_push"):
        calendar_engine.schedule_push(user_id)
    return jsonify({"success": True, "plan": plan["key"], "overridden_rules": plan["overridden_rules"],
                    "deferred": plan["deferred"], **summary})

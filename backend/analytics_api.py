"""Progress, Velocity & Mastery Hub API (JSON, authenticated, user-scoped; POSTs are CSRF-checked
by app.protect_state_changes). The original GET /api/analytics stays unchanged.

    GET  /api/analytics/summary?range=7d|30d|term|all&course=<key>   every chart + KPI on the page
    GET  /api/analytics/export?format=csv|json&range=&course=         study summary download
    GET  /api/achievements                                            Mastery badges (+ newly earned)
    POST /api/achievements/seen   {ids: [...]}                        acknowledge the unlock toast
"""
from __future__ import annotations

import io
import json
from datetime import datetime, timezone

from flask import Blueprint, current_app, jsonify, request, send_file

import achievements
import analytics_engine
import db
from auth import require_auth

analytics_bp = Blueprint("analytics_api", __name__, url_prefix="/api")


def api_error(message, code, status):
    return jsonify({"error": message, "code": code}), status


def _range_arg():
    value = (request.args.get("range") or "7d").lower()
    return value if value in analytics_engine.RANGES else "7d"


def _course_arg():
    value = (request.args.get("course") or "").strip()
    return value[:100] or None


@analytics_bp.route("/analytics/summary", methods=["GET"])
@require_auth
def summary(user_id):
    conn = db.get_db()
    try:
        payload = analytics_engine.build_summary(conn, user_id, _range_arg(), _course_arg())
        conn.commit()            # the velocity profile may have been refreshed
    except Exception:  # noqa: BLE001
        conn.rollback()
        current_app.logger.exception("Analytics summary failed; user_id=%s", user_id)
        return api_error("Couldn't load your analytics. Try again in a moment.", "ANALYTICS_ERROR", 500)
    return jsonify(payload)


@analytics_bp.route("/analytics/export", methods=["GET"])
@require_auth
def export(user_id):
    fmt = (request.args.get("format") or "csv").lower()
    if fmt not in ("csv", "json"):
        return api_error("format must be csv or json.", "VALIDATION_ERROR", 400)
    conn = db.get_db()
    range_key, course = _range_arg(), _course_arg()
    ctx = analytics_engine.prepare(conn, user_id, range_key, course)
    rows = analytics_engine.export_rows(ctx["sessions"], ctx["tasks"], ctx["rng"])
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
    name = f"syllabix-study-summary-{range_key}{'-' + ctx['course'] if ctx['course'] else ''}-{stamp}"
    if fmt == "csv":
        body = analytics_engine.to_csv(rows)
        mimetype = "text/csv"
    else:
        data = analytics_engine.build_summary(conn, user_id, range_key, course)
        data["daily"] = rows
        body = json.dumps(data, indent=2, default=str)
        mimetype = "application/json"
    conn.commit()
    safe = "".join(c if c.isalnum() or c in "-_" else "-" for c in name)
    response = send_file(io.BytesIO(body.encode()), mimetype, as_attachment=True, download_name=f"{safe}.{fmt}")
    response.headers["Cache-Control"] = "no-store"
    return response


@analytics_bp.route("/achievements", methods=["GET"])
@require_auth
def list_achievements(user_id):
    conn = db.get_db()
    try:
        payload = achievements.mastery_payload(conn, user_id)
        conn.commit()
    except Exception:  # noqa: BLE001
        conn.rollback()
        current_app.logger.exception("Mastery badges failed; user_id=%s", user_id)
        return api_error("Couldn't load your badges.", "ACHIEVEMENTS_ERROR", 500)
    return jsonify(payload)


@analytics_bp.route("/achievements/seen", methods=["POST"])
@require_auth
def achievements_seen(user_id):
    data = request.get_json(silent=True)
    ids = data.get("ids") if isinstance(data, dict) else None
    if not isinstance(ids, list) or len(ids) > len(achievements.MASTERY_IDS):
        return api_error("ids must be a list of badge ids.", "VALIDATION_ERROR", 400)
    conn = db.get_db()
    marked = achievements.mark_seen(conn, user_id, [str(i) for i in ids])
    conn.commit()
    return jsonify({"success": True, "marked": marked})

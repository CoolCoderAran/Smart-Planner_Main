"""Onboarding API (Cycle 4): one-question walk-in calibration + sample-week lifecycle.

    POST /api/onboarding/complete       {study_mode, skip_sample?}
    POST /api/onboarding/clear-sample

The dashboard shows the one-question modal while users.onboarding_completed is FALSE.
Answering it stores the study mode, seeds the sample week (sample_seeder) and tells the
browser to start the spotlight tour. Everything here is idempotent, so a double-click or
a second tab can't seed twice or error.
"""
from __future__ import annotations

from flask import Blueprint, current_app, jsonify, request

import db
import sample_seeder
from auth import get_authenticated_user_id

onboarding_bp = Blueprint("onboarding", __name__)


def _error(message, code, status):
    return jsonify({"error": message, "code": code}), status


@onboarding_bp.route("/api/onboarding/complete", methods=["POST"])
def complete_onboarding():
    user_id = get_authenticated_user_id()
    if user_id is None:
        return _error("Unauthorized access.", "AUTH_REQUIRED", 401)

    data = request.get_json(silent=True)
    data = data if isinstance(data, dict) else {}
    study_mode = data.get("study_mode")
    if study_mode not in db.STUDY_MODES:
        return _error("Choose one of the three options to continue.", "INVALID_STUDY_MODE", 400)
    skip_sample = data.get("skip_sample") is True

    db.ensure_onboarding_schema()
    conn = db.get_db()
    row = conn.execute(
        "SELECT onboarding_completed FROM users WHERE id = %s", (user_id,)
    ).fetchone()
    if row is None:
        return _error("Account not found.", "USER_NOT_FOUND", 404)
    already_completed = bool(row["onboarding_completed"])

    # Commit the answer first: even if seeding fails the student is never stuck in the modal.
    conn.execute(
        "UPDATE users SET study_mode = %s, onboarding_completed = TRUE WHERE id = %s",
        (study_mode, user_id),
    )
    conn.commit()

    seeded = {"seeded": False}
    if not already_completed and not skip_sample:
        try:
            seeded = sample_seeder.seed_sample_week(user_id, study_mode, conn=conn)
        except Exception:  # noqa: BLE001
            conn.rollback()
            current_app.logger.exception("Sample week seeding failed; user_id=%s", user_id)
            seeded = {"seeded": False, "reason": "error"}

    return jsonify({
        "success": True,
        "study_mode": study_mode,
        "already_completed": already_completed,
        "has_sample_data": sample_seeder.has_sample_data(conn, user_id),
        "sample": {k: v for k, v in seeded.items() if k in ("seeded", "tasks", "events", "focus_sessions")},
        # Re-answering later recalibrates silently; only a first-time answer opens the tour.
        "start_tour": (not already_completed) and not skip_sample,
    })


@onboarding_bp.route("/api/onboarding/clear-sample", methods=["POST"])
def clear_sample():
    user_id = get_authenticated_user_id()
    if user_id is None:
        return _error("Unauthorized access.", "AUTH_REQUIRED", 401)
    try:
        result = sample_seeder.clear_sample_data(user_id, conn=db.get_db())
    except Exception:  # noqa: BLE001
        db.get_db().rollback()
        current_app.logger.exception("Clearing sample data failed; user_id=%s", user_id)
        return _error("We couldn't clear the sample data. Please try again.", "CLEAR_FAILED", 500)
    if not result.get("cleared"):
        return _error("Account not found.", "USER_NOT_FOUND", 404)
    return jsonify({"success": True, **{k: v for k, v in result.items() if k != "cleared"}})



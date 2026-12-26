"""Onboarding API: the welcome steps of a new account + life of the sample data.

    POST /api/onboarding/complete       {study_mode, timezone?, skip_sample?, sample?: "week" (default) | "semester"}
                                        {skip: true, ...}  leaves the steps: study_mode is optional, no sample by default
    POST /api/onboarding/clear-sample

The dashboard shows the steps while users.onboarding_completed is FALSE. Finishing and skipping both set
it, so nobody is asked twice; after a skip without an answer users.study_mode stays NULL (the app then
uses its default). The page sends one request at the end, with whatever was answered up to there.
Everything here is idempotent, so a double-click or a second tab can't seed twice or error.
"""
from __future__ import annotations

from flask import Blueprint, current_app, jsonify

import db
import milestones
import sample_seeder
import settings_store
from api import api_error, json_body
from auth import require_auth

onboarding_bp = Blueprint("onboarding", __name__)


@onboarding_bp.route("/api/onboarding/complete", methods=["POST"])
@require_auth
def complete_onboarding(user_id):
    data = json_body()
    study_mode = data.get("study_mode")
    skipped = data.get("skip") is True
    if study_mode not in db.STUDY_MODES and not (skipped and study_mode is None):
        return api_error("Choose one of the three options to continue.", "INVALID_STUDY_MODE", 400)
    skip_sample = data.get("skip_sample", skipped) is True          # leaving never loads data nobody asked for

    conn = db.get_db()
    row = conn.execute(
        "SELECT onboarding_completed FROM users WHERE id = %s", (user_id,)
    ).fetchone()
    if row is None:
        return api_error("Account not found.", "USER_NOT_FOUND", 404)
    already_completed = bool(row["onboarding_completed"])

    if data.get("timezone") is not None:            # before the sample data, which is placed around "today"
        _settings, errors = settings_store.apply_changes(conn, user_id, {"timezone": data["timezone"]})
        if errors:
            return api_error(next(iter(errors.values())), "INVALID_TIMEZONE", 400)

    # Commit the answer first: even if seeding fails the student is never stuck in the modal.
    # A skip in a second tab must not erase the answer given in the first.
    study_mode = conn.execute(
        """UPDATE users SET study_mode = COALESCE(%s, study_mode), onboarding_completed = TRUE
            WHERE id = %s RETURNING study_mode""",
        (study_mode, user_id),
    ).fetchone()["study_mode"]
    if not already_completed:
        milestones.reach(conn, user_id, "onboarding_completed", "skipped" if skipped else "ok")
    conn.commit()

    seeded = {"seeded": False}
    if not already_completed and not skip_sample:
        try:
            seeded = sample_seeder.seed_sample_week(user_id, study_mode, conn=conn,
                                                    semester=data.get("sample") == "semester")
        except Exception:  # noqa: BLE001
            conn.rollback()
            current_app.logger.exception("Seeding the sample data failed; user_id=%s", user_id)
            seeded = {"seeded": False, "reason": "error"}

    return jsonify({
        "success": True,
        "study_mode": study_mode,
        "already_completed": already_completed,
        "has_sample_data": sample_seeder.has_sample_data(conn, user_id),
        "sample": {k: v for k, v in seeded.items() if k in ("seeded", "tasks", "events", "focus_sessions", "rules")},
        # Re-answering later recalibrates silently; only a first-time answer opens the tour.
        "start_tour": (not already_completed) and not skip_sample,
    })


@onboarding_bp.route("/api/onboarding/clear-sample", methods=["POST"])
@require_auth
def clear_sample(user_id):
    try:
        result = sample_seeder.clear_sample_data(user_id, conn=db.get_db())
    except Exception:  # noqa: BLE001
        db.get_db().rollback()
        current_app.logger.exception("Clearing sample data failed; user_id=%s", user_id)
        return api_error("We couldn’t clear the sample data. Please try again.", "CLEAR_FAILED", 500)
    if not result.get("cleared"):
        return api_error("Account not found.", "USER_NOT_FOUND", 404)
    return jsonify({"success": True, **{k: v for k, v in result.items() if k != "cleared"}})



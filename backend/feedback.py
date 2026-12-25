"""Feedback / Report a bug: a message and the page it was written on, straight into ``user_feedback``.

    POST /api/feedback    {message, kind: "idea" | "bug", route}

Of the page only the pattern of its address is kept ("/reset-password/<token>"), so that no key, number or search in it is
ever stored. Things that look like a password or a key are taken out of the message, too. What a guest of the demo writes
has no ``user_id``: it would be deleted with the account a day later.
"""
from flask import Blueprint, current_app, jsonify
from werkzeug.exceptions import HTTPException
from werkzeug.routing import RequestRedirect

import db
import throttle
from api import api_error, json_body
from auth import is_guest, require_auth
from calendar_providers.base import redact
from settings_store import CONTROL_CHARS_RE

feedback_bp = Blueprint("feedback", __name__)

KINDS = ("idea", "bug")
MAX_MESSAGE_LENGTH = 2000
LIMITS = ((5, 60 * 60), (15, 24 * 60 * 60))         # (messages, seconds)


def route_pattern(address):
    """The page an address belongs to, without anything that varies: "/planner?task=7" is "/planner"."""
    path = str(address or "").split("?")[0].split("#")[0]
    try:
        rule, _values = current_app.url_map.bind("").match(path, method="GET", return_rule=True)
        return rule.rule[:200]
    except (HTTPException, RequestRedirect):
        return "unknown"


@feedback_bp.route("/api/feedback", methods=["POST"])
@require_auth
def send_feedback(user_id):
    data = json_body()
    message = CONTROL_CHARS_RE.sub("", redact(str(data.get("message") or ""))).strip()
    kind = data.get("kind", "idea")
    if not message:
        return api_error("Write a few words first.", "MESSAGE_REQUIRED", 400)
    if len(message) > MAX_MESSAGE_LENGTH:
        return api_error(f"Keep it under {MAX_MESSAGE_LENGTH:,} characters, please.", "MESSAGE_TOO_LONG", 400)
    if kind not in KINDS:
        return api_error("Choose an idea or a bug.", "INVALID_KIND", 400)
    wait = throttle.acquire(*((f"feedback/{seconds}", throttle.who(user_id), count, seconds) for count, seconds in LIMITS))
    if wait:
        return throttle.refusal(wait)
    conn = db.get_db()
    conn.execute("INSERT INTO user_feedback (user_id, kind, message, route) VALUES (%s, %s, %s, %s)",
                 (None if is_guest() else user_id, kind, message, route_pattern(data.get("route"))))
    conn.commit()
    return jsonify({"success": True, "message": "Thank you. We read every message."}), 201

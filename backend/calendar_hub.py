"""HTTP API for multi-provider calendar sync (MegaCycle 1).

Mounted beside calendar_sync.calendar_bp under /api/calendar. The Google routes keep their
original paths, so the redirect URI already registered in Google Cloud keeps working.

Guarantees for every response in this module
  * no OAuth token, app-specific password, Apple ID password or private feed/subscription URL is
    ever included (connections are serialised by calendar_engine._public, which has no such fields);
  * provider errors are shown as their classified, redacted messages only.
"""
from __future__ import annotations

import hashlib
import os
import secrets
import time
from functools import wraps

from flask import (Blueprint, Response, jsonify, redirect, request, session, url_for)

import calendar_engine as engine
import calendar_stats
import db
import throttle
from auth import require_auth, same_secret
from calendar_providers import PROVIDER_LABELS, apple, google, microsoft
from calendar_providers import ics as ics_module
from calendar_providers.base import ProviderError, sanitize_error

calendar_hub_bp = Blueprint("calendar_hub", __name__, url_prefix="/api/calendar")
calendar_feed_bp = Blueprint("calendar_feed", __name__)

MAX_UPLOAD = 6 * 1024 * 1024
OAUTH_MAX_AGE = 15 * 60


def _error(message, code, status=400, **extra):
    return jsonify({"error": message, "code": code, **extra}), status


def _public_base():
    return os.environ.get("APP_BASE_URL", "").strip().rstrip("/") or request.url_root.rstrip("/")


def _json():
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def _connections_payload(conn, user_id):
    return {"connections": engine.list_connections(conn, user_id), "providers": engine.provider_availability()}


def manual_sync(view):
    @wraps(view)
    def limited(user_id, *args, **kwargs):
        wait = throttle.acquire(("cal_sync_user", user_id, 20, 600))
        if wait:
            return _error(throttle.retry_message(wait), "RATE_LIMITED", 429, retry_after=wait)
        try:
            with engine.syncing(user_id):
                return view(user_id, *args, **kwargs)
        except engine.AlreadySyncing as exc:
            return _error(exc.message, "SYNC_RUNNING", 409)
    return limited


# ===========================================================================
# connections
# ===========================================================================

@calendar_hub_bp.route("/connections", methods=["GET"])
@require_auth
def list_connections(user_id):
    conn = db.get_db()
    queued = engine.opportunistic_sync(conn, user_id)          # stale-while-revalidate, off-thread
    payload = _connections_payload(conn, user_id)
    payload["refreshing"] = bool(queued)
    return jsonify(payload)


@calendar_hub_bp.route("/connections/<int:connection_id>", methods=["PATCH", "POST"])
@require_auth
def update_connection(user_id, connection_id):
    data, conn = _json(), db.get_db()
    ok = True
    if "visible" in data:
        ok = engine.set_visibility(conn, user_id, connection_id, bool(data["visible"])) and ok
    if "is_default_target" in data:
        target = connection_id if data["is_default_target"] else None
        if not engine.set_default_target(conn, user_id, target):
            return _error("That calendar is read-only, so new events can't be sent to it.", "NOT_WRITABLE", 400)
    if not ok:
        return _error("Calendar not found.", "NOT_FOUND", 404)
    return jsonify(_connections_payload(conn, user_id))


@calendar_hub_bp.route("/default-target", methods=["POST"])
@require_auth
def default_target(user_id):
    value = _json().get("connection_id")
    conn = db.get_db()
    if value is not None and (not isinstance(value, int) or isinstance(value, bool)):
        return _error("Choose a calendar.", "BAD_REQUEST", 400)
    if not engine.set_default_target(conn, user_id, value):
        return _error("That calendar is read-only, so new events can't be sent to it.", "NOT_WRITABLE", 400)
    return jsonify(_connections_payload(conn, user_id))


@calendar_hub_bp.route("/connections/<int:connection_id>", methods=["DELETE"])
@require_auth
def delete_connection(user_id, connection_id):
    keep = str(request.args.get("keep_events", "")).lower() in ("1", "true", "yes")
    conn = db.get_db()
    if not engine.delete_connection(conn, user_id, connection_id, keep_events=keep):
        return _error("Calendar not found.", "NOT_FOUND", 404)
    return jsonify(_connections_payload(conn, user_id))


@calendar_hub_bp.route("/sync", methods=["POST"])
@require_auth
@manual_sync
def sync_everything(user_id):
    conn = db.get_db()
    results = engine.sync_all(conn, user_id, "manual")
    return jsonify({"results": results, **_connections_payload(conn, user_id)})


@calendar_hub_bp.route("/connections/<int:connection_id>/sync", methods=["POST"])
@require_auth
@manual_sync
def sync_one(user_id, connection_id):
    conn = db.get_db()
    try:
        result = engine.sync_connection(conn, user_id, connection_id, "manual")
    except LookupError:
        return _error("Calendar not found.", "NOT_FOUND", 404)
    return jsonify({"results": [result], **_connections_payload(conn, user_id)})


# ===========================================================================
# Google (same paths as before)
# ===========================================================================

def _google_redirect_uri():
    return os.environ.get("GOOGLE_REDIRECT_URI", "").strip() or f"{_public_base()}/api/calendar/google/callback"


@calendar_hub_bp.route("/google/status", methods=["GET"])
@require_auth
def google_status(user_id):
    conn = db.get_db()
    mine = [c for c in engine.list_connections(conn, user_id) if c["provider"] == "google"]
    first = mine[0] if mine else None
    return jsonify({"configured": google.configured(), "connected": first is not None,
                    "last_synced_at": first["last_synced_at"] if first else None,
                    "status": first["status"] if first else None, "can_write": first["can_write"] if first else None})


@calendar_hub_bp.route("/google/connect", methods=["GET"])
@require_auth
def google_connect(user_id):
    if not google.configured():
        return _error("Google Calendar sync isn't set up on this server. Set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET.",
                      "GOOGLE_NOT_CONFIGURED", 503)
    state = secrets.token_urlsafe(24)
    session["google_oauth_state"] = state
    session["google_oauth_ts"] = int(time.time())
    return redirect(google.authorization_url(state, _google_redirect_uri()))


@calendar_hub_bp.route("/google/callback", methods=["GET"])
@require_auth
def google_callback(user_id):
    if not google.configured():
        return _error("Google Calendar sync isn't set up on this server.", "GOOGLE_NOT_CONFIGURED", 503)
    if request.args.get("error"):
        return redirect(url_for("calendar_page", gcal_error=request.args["error"][:40]))
    expected = session.pop("google_oauth_state", None)
    started = session.pop("google_oauth_ts", 0)
    state = request.args.get("state", "")
    if not expected or not same_secret(state, expected) or time.time() - started > OAUTH_MAX_AGE:
        return _error("That Google sign-in expired. Please try connecting again.", "OAUTH_STATE_MISMATCH", 400)
    code = request.args.get("code")
    if not code:
        return _error("Missing authorization code.", "OAUTH_CODE_MISSING", 400)
    conn = db.get_db()
    try:
        tokens = google.exchange_code(code, _google_redirect_uri())
    except ProviderError:
        return redirect(url_for("calendar_page", gcal_error="token_exchange_failed"))
    access = tokens.get("access_token")
    if not access:
        return redirect(url_for("calendar_page", gcal_error="missing_access_token"))
    scope = tokens.get("scope", "")
    # The old code never looked at this. Under Google's granular consent a student can untick
    # "edit", which silently turns every export into a 403. Record it and tell them.
    can_write = google.has_write_scope(scope)
    cid = engine.create_connection(
        conn, user_id, "google", "primary", display_name="Google Calendar",
        account_label=google.primary_calendar_label(access), access_token=access,
        refresh_token=tokens.get("refresh_token"), expires_in=tokens.get("expires_in"),
        scope=scope, can_write=can_write)
    engine.sync_in_background(user_id, [cid])
    params = {"gcal_connected": "1"}
    if not can_write:
        params["gcal_readonly"] = "1"
    return redirect(url_for("calendar_page", **params))


@calendar_hub_bp.route("/google/disconnect", methods=["POST"])
@require_auth
def google_disconnect(user_id):
    conn = db.get_db()
    for c in engine.list_connections(conn, user_id):
        if c["provider"] == "google":
            engine.delete_connection(conn, user_id, c["id"], keep_events=False)
    conn.execute("DELETE FROM google_calendar_accounts WHERE user_id = %s", (user_id,))
    conn.commit()
    return jsonify({"message": "Google Calendar disconnected."})


@calendar_hub_bp.route("/google/sync", methods=["POST"])
@require_auth
@manual_sync
def google_sync(user_id):
    conn = db.get_db()
    ids = [c["id"] for c in engine.list_connections(conn, user_id) if c["provider"] == "google"]
    if not ids:
        return _error("Connect Google Calendar first.", "GOOGLE_NOT_CONNECTED", 400)
    results = [engine.sync_connection(conn, user_id, cid, "manual") for cid in ids]
    failed = next((r for r in results if r["status"] != "ok"), None)
    if failed:
        return _error(failed["error"] or "Google sync failed.", "SYNC_FAILED", 502, needs_reauth=failed["needs_reauth"])
    return jsonify({"message": "Google Calendar synced.", "pulled": sum(r["pulled"] for r in results),
                    "exported": sum(r["pushed"] for r in results), "deleted": sum(r["deleted"] for r in results),
                    "conflicts": sum(r["conflicts"] for r in results)})


# ===========================================================================
# Microsoft
# ===========================================================================

def _ms_redirect_uri():
    return os.environ.get("MS_REDIRECT_URI", "").strip() or f"{_public_base()}/api/calendar/microsoft/callback"


@calendar_hub_bp.route("/microsoft/connect", methods=["GET"])
@require_auth
def microsoft_connect(user_id):
    if not microsoft.configured():
        return _error(microsoft.SETUP_HINT, "MS_NOT_CONFIGURED", 503)
    verifier, challenge = microsoft.pkce_pair()
    state = secrets.token_urlsafe(24)
    session["ms_oauth"] = {"state": state, "verifier": verifier, "ts": int(time.time())}
    return redirect(microsoft.authorization_url(state, _ms_redirect_uri(), challenge))


@calendar_hub_bp.route("/microsoft/callback", methods=["GET"])
@require_auth
def microsoft_callback(user_id):
    if not microsoft.configured():
        return _error(microsoft.SETUP_HINT, "MS_NOT_CONFIGURED", 503)
    pending = session.pop("ms_oauth", None)
    if request.args.get("error"):
        return redirect(url_for("calendar_page", outlook_error=request.args["error"][:40]))
    if (not pending or not same_secret(request.args.get("state"), pending["state"])
            or time.time() - pending["ts"] > OAUTH_MAX_AGE or not request.args.get("code")):
        return _error("That Microsoft sign-in expired. Please try connecting again.", "OAUTH_STATE_MISMATCH", 400)
    conn = db.get_db()
    try:
        tokens = microsoft.exchange_code(request.args["code"], _ms_redirect_uri(), pending["verifier"])
    except ProviderError:
        return redirect(url_for("calendar_page", outlook_error="token_exchange_failed"))
    access = tokens.get("access_token")
    if not access:
        return redirect(url_for("calendar_page", outlook_error="missing_access_token"))
    scope = tokens.get("scope", "")
    cid = engine.create_connection(
        conn, user_id, "microsoft", "primary", display_name="Outlook Calendar",
        account_label=microsoft.account_label(access), access_token=access,
        refresh_token=tokens.get("refresh_token"), expires_in=tokens.get("expires_in"), scope=scope,
        can_write="calendars.readwrite" in scope.lower())
    engine.sync_in_background(user_id, [cid])
    return redirect(url_for("calendar_page", outlook_connected="1"))


# ===========================================================================
# Apple iCloud (CalDAV, app-specific password)
# ===========================================================================

@calendar_hub_bp.route("/apple/connect", methods=["POST"])
@require_auth
def apple_connect(user_id):
    data = _json()
    apple_id, password = str(data.get("apple_id", "")).strip(), str(data.get("app_password", "")).strip()
    if "@" not in apple_id or len(apple_id) > 254 or not (8 <= len(password) <= 64):
        return _error("Enter your Apple ID email and an app-specific password (it looks like xxxx-xxxx-xxxx-xxxx).",
                      "VALIDATION_ERROR", 400)
    wait = throttle.acquire(("apple_connect", user_id, 8, 900))
    if wait:
        return _error(throttle.retry_message(wait), "RATE_LIMITED", 429, retry_after=wait)
    try:
        calendars = apple.discover(apple_id, password)
    except ProviderError as exc:
        status = 401 if exc.code == "auth" else (502 if exc.retryable else 400)
        return _error(sanitize_error(exc.message, password, apple_id), "APPLE_" + exc.code.upper(), status)
    if not calendars:
        return _error("We connected to iCloud but found no event calendars.", "APPLE_NO_CALENDARS", 400)
    conn = db.get_db()
    ids = [engine.create_connection(conn, user_id, "apple", url, display_name=name, account_label=apple_id,
                                    credentials={"username": apple_id, "password": password}, can_write=True)
           for url, name in calendars]
    engine.sync_in_background(user_id, ids)
    return jsonify({"created": len(ids), **_connections_payload(conn, user_id)}), 201


# ===========================================================================
# .ics import / subscription
# ===========================================================================

@calendar_hub_bp.route("/ics/import", methods=["POST"])
@require_auth
def ics_import(user_id):
    conn = db.get_db()
    wait = throttle.acquire(("ics_import", user_id, 20, 600))
    if wait:
        return _error(throttle.retry_message(wait), "RATE_LIMITED", 429, retry_after=wait)
    request.max_content_length = MAX_UPLOAD                    # a pasted calendar may be longer than other JSON
    if request.content_length and request.content_length > MAX_UPLOAD:
        return _error("That file is too large (5 MB limit).", "TOO_LARGE", 413)
    try:
        upload = request.files.get("file")
        data = _json() if request.is_json else request.form
        if upload is not None:
            raw = upload.read(MAX_UPLOAD + 1)
            if len(raw) > ics_module.MAX_ICS_BYTES:
                return _error("That file is too large (5 MB limit).", "TOO_LARGE", 413)
            name = (upload.filename or "Imported .ics")[:120]
            result = engine.import_ics_text(conn, user_id, raw.decode("utf-8-sig", errors="replace"), name)
            conn.commit()
        elif str(data.get("text", "")).strip():
            text = str(data["text"])
            if len(text.encode("utf-8")) > ics_module.MAX_ICS_BYTES:
                return _error("That calendar text is too large (5 MB limit).", "TOO_LARGE", 413)
            result = engine.import_ics_text(conn, user_id, text, "Pasted .ics")
            conn.commit()
        elif str(data.get("url", "")).strip():
            url, name = str(data["url"]).strip(), str(data.get("name", "")).strip() or None
            if str(data.get("subscribe", "")).lower() in ("1", "true", "yes", "on"):
                with engine.syncing(user_id):
                    sync = engine.subscribe_ics_url(conn, user_id, url, name)
                if sync["status"] != "ok":
                    return _error(sync["error"] or "We couldn't read that calendar link.", "ICS_FETCH_FAILED", 400)
                result = {"subscribed": True, "total": sync["pulled"], "created": sync["pulled"], "updated": 0,
                          "unchanged": 0, "removed": sync["deleted"], "skipped": 0}
            else:
                db.release_db()     # nothing pending; don't pin a connection while their server answers
                with engine.syncing(user_id):
                    text = ics_module.safe_fetch(url)
                conn = db.get_db()
                result = engine.import_ics_text(conn, user_id, text, name or "Imported link")
                conn.commit()
        else:
            return _error("Upload a .ics file, paste calendar text, or enter a calendar link.", "VALIDATION_ERROR", 400)
    except ProviderError as exc:
        db.release_db()             # rolls back
        return _error(sanitize_error(exc.message), "ICS_" + exc.code.upper(), 502 if exc.retryable else 400)
    return jsonify({"result": result, **_connections_payload(conn, user_id)}), 201


# ===========================================================================
# private subscription feed + download
# ===========================================================================

def _feed_url(token):
    return f"{_public_base()}/calendar/feed/{token}.ics"


@calendar_hub_bp.route("/subscription", methods=["GET"])
@require_auth
def subscription_info(user_id):
    conn = db.get_db()
    row = conn.execute("SELECT created_at, rotated_at, last_accessed_at FROM calendar_feeds WHERE user_id = %s", (user_id,)).fetchone()
    if row is None:
        return jsonify({"enabled": False})
    token = engine.ensure_feed_token(conn, user_id)
    return jsonify({"enabled": True, "url": _feed_url(token), "webcal_url": _feed_url(token).replace("https://", "webcal://").replace("http://", "webcal://"),
                    "last_accessed_at": row["last_accessed_at"].isoformat() + "Z" if row["last_accessed_at"] else None})


@calendar_hub_bp.route("/subscription/enable", methods=["POST"])
@require_auth
def subscription_enable(user_id):
    token = engine.ensure_feed_token(db.get_db(), user_id)
    return jsonify({"enabled": True, "url": _feed_url(token), "webcal_url": _feed_url(token).replace("https://", "webcal://").replace("http://", "webcal://")})


@calendar_hub_bp.route("/subscription/regenerate", methods=["POST"])
@require_auth
def subscription_regenerate(user_id):
    token = engine.rotate_feed_token(db.get_db(), user_id)
    return jsonify({"enabled": True, "url": _feed_url(token), "webcal_url": _feed_url(token).replace("https://", "webcal://").replace("http://", "webcal://"),
                    "message": "New private link created. The old one no longer works."})


@calendar_hub_bp.route("/subscription/disable", methods=["POST"])
@require_auth
def subscription_disable(user_id):
    conn = db.get_db()
    conn.execute("DELETE FROM calendar_feeds WHERE user_id = %s", (user_id,))
    conn.commit()
    return jsonify({"enabled": False})


def _ics_response(body: bytes, *, filename, disposition="inline", etag=None):
    response = Response(body, mimetype="text/calendar")
    response.headers["Content-Type"] = "text/calendar; charset=utf-8"
    response.headers["Content-Disposition"] = f'{disposition}; filename="{filename}"'
    response.headers["Cache-Control"] = "private, max-age=300"
    response.headers["Referrer-Policy"] = "no-referrer"          # the URL contains a secret
    response.headers["X-Robots-Tag"] = "noindex, nofollow"
    if etag:
        response.headers["ETag"] = etag
    return response


@calendar_feed_bp.route("/calendar/feed/<token>.ics", methods=["GET"])
def private_feed(token):
    """Read-only, tokenised, no login: the unguessable token IS the credential."""
    ip = throttle.client_ip()
    if throttle.check("feed_bad_ip", ip, 60, 3600):
        return Response("Too many invalid requests.", status=429, headers={"Retry-After": "3600"})
    conn = db.get_db()
    user_id = engine.user_for_feed_token(conn, token)
    if user_id is None:
        throttle.record("feed_bad_ip", ip)
        return Response("Not found.", status=404, mimetype="text/plain")
    body = ics_module.build_ics(engine.feed_events(conn, user_id), "Syllabix")
    etag = '"' + hashlib.sha1(_stable(body)).hexdigest() + '"'
    if request.headers.get("If-None-Match") == etag:
        response = Response(status=304)
        response.headers["ETag"] = etag
        return response
    return _ics_response(body, filename="syllabix.ics", etag=etag)


def _stable(body: bytes) -> bytes:
    """DTSTAMP changes every request; strip it so the ETag only moves when content does."""
    return b"\n".join(line for line in body.split(b"\r\n") if not line.startswith(b"DTSTAMP"))


@calendar_feed_bp.route("/calendar/export.ics", methods=["GET"])
@require_auth
def export_ics(user_id):
    body = ics_module.build_ics(engine.feed_events(db.get_db(), user_id), "Syllabix")
    return _ics_response(body, filename="syllabix-calendar.ics", disposition="attachment")


# ===========================================================================
# stats, history, conflicts
# ===========================================================================

@calendar_hub_bp.route("/stats", methods=["GET"])
@require_auth
def stats(user_id):
    return jsonify(calendar_stats.compute(db.get_db(), user_id))


@calendar_hub_bp.route("/sync-history", methods=["GET"])
@require_auth
def sync_history(user_id):
    limit = min(max(request.args.get("limit", 20, type=int), 1), 100)
    rows = db.get_db().execute("SELECT * FROM sync_history WHERE user_id = %s ORDER BY started_at DESC, id DESC LIMIT %s",
                               (user_id, limit)).fetchall()
    return jsonify({"history": [{
        "provider": r["provider"], "provider_label": PROVIDER_LABELS.get(r["provider"], r["provider"]),
        "trigger": r["trigger"], "status": r["status"], "pulled": r["pulled"], "pushed": r["pushed"],
        "deleted": r["deleted"], "conflicts": r["conflicts"], "error": r["error"],
        "started_at": r["started_at"].isoformat() + "Z", "duration_ms": r["duration_ms"]} for r in rows]})


@calendar_hub_bp.route("/events/<int:event_id>/dismiss-conflict", methods=["POST"])
@require_auth
def dismiss_conflict(user_id, event_id):
    conn = db.get_db()
    n = conn.execute("UPDATE events SET sync_status = 'synced', conflict_note = NULL "
                     "WHERE id = %s AND user_id = %s AND sync_status = 'conflict'", (event_id, user_id)).rowcount
    conn.commit()
    return jsonify({"dismissed": n > 0})



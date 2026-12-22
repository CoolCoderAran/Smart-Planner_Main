"""Google Calendar provider: OAuth two-way sync.

What changed from the old inline implementation (and why exports "never pushed")
  * refresh-on-401: an expired/revoked access token is refreshed once and the call retried;
    only a dead refresh token (invalid_grant) asks the student to reconnect.
  * incremental pulls with syncToken; HTTP 410 Gone -> automatic full resync.
  * real outbound create / update (If-Match etag) / delete.
  * errors are CLASSIFIED and raised, never swallowed: a 403 "insufficient scope" (the student
    declined the write permission under Google's granular consent) is reported as exactly that.
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlencode

from timezones import parse_utc, utc_text

from .base import (Connection, Provider, ProviderError, PullResult, PushResult, RemoteConflict,
                   RemoteEvent, RemoteGone, SyncTokenExpired, Window, all_day_bounds, guarded,
                   http, naive_utc, rfc3339, sanitize_error)

API = "https://www.googleapis.com/calendar/v3"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
SCOPE_READ = "https://www.googleapis.com/auth/calendar.readonly"
SCOPE_WRITE = "https://www.googleapis.com/auth/calendar.events"
SCOPES = f"{SCOPE_READ} {SCOPE_WRITE}"
REFRESH_SKEW = timedelta(seconds=120)
RATE_LIMIT_REASONS = {"rateLimitExceeded", "userRateLimitExceeded", "quotaExceeded", "backendError"}


# ---------------------------------------------------------------------------
# OAuth helpers (used by the connect/callback routes)
# ---------------------------------------------------------------------------

def configured() -> bool:
    return bool(os.environ.get("GOOGLE_CLIENT_ID") and os.environ.get("GOOGLE_CLIENT_SECRET"))


def has_write_scope(scope: str) -> bool:
    granted = (scope or "").split()
    return SCOPE_WRITE in granted or "https://www.googleapis.com/auth/calendar" in granted


def authorization_url(state: str, redirect_uri: str) -> str:
    return AUTH_URL + "?" + urlencode({
        "client_id": os.environ["GOOGLE_CLIENT_ID"], "redirect_uri": redirect_uri,
        "response_type": "code", "scope": SCOPES, "access_type": "offline",
        # consent guarantees a refresh token; include_granted_scopes keeps sign-in scopes.
        "prompt": "consent", "include_granted_scopes": "true", "state": state,
    })


def exchange_code(code: str, redirect_uri: str) -> dict:
    resp = guarded(lambda: http.request("POST", TOKEN_URL, data={
        "code": code, "client_id": os.environ["GOOGLE_CLIENT_ID"],
        "client_secret": os.environ["GOOGLE_CLIENT_SECRET"],
        "redirect_uri": redirect_uri, "grant_type": "authorization_code"}))
    if resp.status_code != 200:
        raise ProviderError("Google didn't accept the sign-in. Please try connecting again.", "oauth", status=resp.status_code)
    return resp.json()


def primary_calendar_label(access_token: str) -> str:
    """Best-effort label (the account's email) for the connections list."""
    try:
        resp = http.request("GET", f"{API}/calendars/primary", headers={"Authorization": f"Bearer {access_token}"})
        if resp.status_code == 200:
            return str(resp.json().get("id") or "")[:200]
    except Exception:  # noqa: BLE001 - cosmetic only
        pass
    return ""


# ---------------------------------------------------------------------------
# mapping
# ---------------------------------------------------------------------------

def _to_remote(item: dict) -> RemoteEvent:
    external_id = item["id"]
    if item.get("status") == "cancelled":
        return RemoteEvent(external_id=external_id, deleted=True, etag=item.get("etag"))
    start, end = item.get("start", {}), item.get("end", {})
    if "date" in start:
        is_all_day, start_time, end_time = 1, start["date"], end.get("date") or start["date"]
    else:
        s, e = parse_utc(start.get("dateTime")), parse_utc(end.get("dateTime"))
        if s is None or e is None:
            return RemoteEvent(external_id=external_id, deleted=True)   # unusable item
        is_all_day, start_time, end_time = 0, utc_text(s), utc_text(e)
    modified = parse_utc(item.get("updated"))
    return RemoteEvent(
        external_id=external_id,
        title=(item.get("summary") or "(No title)")[:255],
        description=(item.get("description") or "")[:2000],
        location=(item.get("location") or "")[:255],
        start_time=start_time, end_time=end_time, is_all_day=is_all_day,
        etag=item.get("etag"), modified_at=naive_utc(modified), category="Google Calendar",
        # Google omits the field for busy events; all-day events are created "free" by default.
        transparency="transparent" if item.get("transparency") == "transparent" else "opaque",
    )


def _body(event: dict) -> dict:
    body = {"summary": event["title"], "description": event.get("description") or "",
            "location": event.get("location") or ""}
    if event.get("is_all_day"):
        start, end = all_day_bounds(event)
        body["start"], body["end"] = {"date": start}, {"date": end}
    else:
        body["start"] = {"dateTime": rfc3339(event["start_time"]), "timeZone": "UTC"}
        body["end"] = {"dateTime": rfc3339(event["end_time"]), "timeZone": "UTC"}
    return body


class GoogleProvider(Provider):
    name = "google"
    label = "Google Calendar"
    supports_push = True

    # -- auth ---------------------------------------------------------------
    def _refresh(self, conn: Connection) -> None:
        if not conn.refresh_token:
            raise ProviderError("Google needs you to reconnect your calendar.", "reauth", needs_reauth=True)
        resp = guarded(lambda: http.request("POST", TOKEN_URL, data={
            "client_id": os.environ.get("GOOGLE_CLIENT_ID", ""), "client_secret": os.environ.get("GOOGLE_CLIENT_SECRET", ""),
            "refresh_token": conn.refresh_token, "grant_type": "refresh_token"}))
        if resp.status_code == 200:
            data = resp.json()
            conn.access_token = data["access_token"]
            conn.token_expiry = naive_utc(datetime.now(timezone.utc) + timedelta(seconds=int(data.get("expires_in", 3600))))
            conn.refresh_token = data.get("refresh_token") or conn.refresh_token    # Google may rotate it
            conn.granted_scope = data.get("scope") or conn.granted_scope
            if conn.save_tokens:
                conn.save_tokens(conn.access_token, conn.refresh_token, conn.token_expiry, conn.granted_scope)
            return
        try:
            reason = resp.json().get("error", "")
        except ValueError:
            reason = ""
        if resp.status_code in (400, 401) and reason in ("invalid_grant", "invalid_client", "unauthorized_client"):
            raise ProviderError("Google access was revoked or expired. Please reconnect your calendar.",
                                "reauth", needs_reauth=True, status=resp.status_code)
        raise ProviderError("Couldn't refresh the Google sign-in right now.", "refresh_failed",
                            retryable=resp.status_code >= 500 or resp.status_code == 429, status=resp.status_code)

    def _ensure_token(self, conn: Connection) -> None:
        soon = datetime.now(timezone.utc).replace(tzinfo=None) + REFRESH_SKEW
        if not conn.access_token or (conn.token_expiry and conn.token_expiry <= soon):
            self._refresh(conn)

    def _request(self, conn: Connection, method: str, url: str, *, params=None, json=None, headers=None):
        """Authenticated call with silent refresh-on-401 and classified failures."""
        self._ensure_token(conn)
        for attempt in (1, 2):
            merged = {"Authorization": f"Bearer {conn.access_token}", **(headers or {})}
            resp = guarded(lambda: http.request(method, url, params=params, json=json, headers=merged))
            if resp.status_code == 401 and attempt == 1:
                self._refresh(conn)            # silent refresh, then retry once
                continue
            break
        return self._classify(resp, conn)

    @staticmethod
    def _error_detail(resp):
        try:
            err = resp.json().get("error", {})
            return (err.get("errors") or [{}])[0].get("reason", ""), err.get("message", "")
        except (ValueError, AttributeError):
            return "", ""

    def _classify(self, resp, conn):
        code = resp.status_code
        if code < 300:
            return resp
        reason, message = self._error_detail(resp)
        if code == 401:
            raise ProviderError("Google rejected the saved sign-in. Please reconnect your calendar.", "reauth",
                                needs_reauth=True, status=401)
        if code == 403 and reason not in RATE_LIMIT_REASONS:
            raise ProviderError(
                "Google didn't grant permission to edit your calendar. Reconnect and keep the "
                "“View and edit events” permission ticked.", "scope", needs_reauth=True, status=403)
        if code in (404, 410):          # the caller knows whether 410 means "stale sync token"
            raise RemoteGone(status=code)
        if code == 412:
            raise RemoteConflict()
        if code == 429 or code >= 500 or (code == 403 and reason in RATE_LIMIT_REASONS):
            raise ProviderError("Google is busy right now. We'll retry shortly.", "rate_limited", retryable=True, status=code)
        raise ProviderError(f"Google rejected the request: {sanitize_error(message or reason or code, conn.access_token)}",
                            "bad_request", status=code)

    # -- pull ---------------------------------------------------------------
    def _list_all(self, conn: Connection, sync_token, window: Window):
        url = f"{API}/calendars/{quote(conn.external_calendar_id, safe='')}/events"
        params = {"singleEvents": "true", "showDeleted": "true", "maxResults": 250}
        if sync_token:
            params["syncToken"] = sync_token
        else:
            params["timeMin"] = rfc3339(utc_text(window.start))
            params["timeMax"] = rfc3339(utc_text(window.end))
        events, next_token = [], None
        while True:
            try:
                data = self._request(conn, "GET", url, params=params).json()
            except RemoteGone as gone:
                if gone.status == 410 and sync_token:
                    raise SyncTokenExpired() from None      # token no longer valid -> full resync
                raise
            events.extend(_to_remote(item) for item in data.get("items", []))
            if data.get("nextPageToken"):
                params["pageToken"] = data["nextPageToken"]
                continue
            next_token = data.get("nextSyncToken")
            return events, next_token

    def pull(self, conn: Connection, window: Window) -> PullResult:
        full = not conn.sync_token
        try:
            events, token = self._list_all(conn, conn.sync_token, window)
        except SyncTokenExpired:
            # 410 Gone: our token is stale. Forget it and rebuild from a full listing.
            full = True
            events, token = self._list_all(conn, None, window)
        return PullResult(events=events, next_sync_token=token, full=full)

    # -- push ---------------------------------------------------------------
    def _events_url(self, conn, external_id=None):
        base = f"{API}/calendars/{quote(conn.external_calendar_id, safe='')}/events"
        return f"{base}/{quote(external_id, safe='')}" if external_id else base

    @staticmethod
    def _result(data) -> PushResult:
        return PushResult(external_id=data["id"], etag=data.get("etag"), modified_at=naive_utc(parse_utc(data.get("updated"))))

    def push_create(self, conn, event):
        data = self._request(conn, "POST", self._events_url(conn), params={"sendUpdates": "none"}, json=_body(event)).json()
        return self._result(data)

    def push_update(self, conn, event):
        headers = {"If-Match": event["etag"]} if event.get("etag") else None
        data = self._request(conn, "PATCH", self._events_url(conn, event["external_id"]),
                             params={"sendUpdates": "none"}, json=_body(event), headers=headers).json()
        return self._result(data)

    def push_delete(self, conn, event):
        try:
            self._request(conn, "DELETE", self._events_url(conn, event["external_id"]), params={"sendUpdates": "none"})
        except RemoteGone:
            return          # already gone: the outcome we wanted

    def fetch(self, conn, external_id):
        try:
            return _to_remote(self._request(conn, "GET", self._events_url(conn, external_id)).json())
        except RemoteGone:
            return None



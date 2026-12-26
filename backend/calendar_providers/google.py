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

from urllib.parse import quote, urlencode

import config
from timezones import parse_utc, utc_iso, utc_text

from .base import (Connection, OAuthProvider, ProviderError, PullResult, PushResult, RemoteConflict,
                   RemoteEvent, RemoteGone, SyncTokenExpired, Window, all_day_bounds, guarded,
                   http, naive_utc, sanitize_error, tokens_from)

API = "https://www.googleapis.com/calendar/v3"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
SCOPE_READ = "https://www.googleapis.com/auth/calendar.readonly"
SCOPE_WRITE = "https://www.googleapis.com/auth/calendar.events"
SCOPES = f"{SCOPE_READ} {SCOPE_WRITE}"
RATE_LIMIT_REASONS = {"rateLimitExceeded", "userRateLimitExceeded", "quotaExceeded", "backendError"}


# ---------------------------------------------------------------------------
# OAuth helpers (used by the connect/callback routes)
# ---------------------------------------------------------------------------


def has_write_scope(scope: str) -> bool:
    granted = (scope or "").split()
    return SCOPE_WRITE in granted or "https://www.googleapis.com/auth/calendar" in granted


def authorization_url(state: str, redirect_uri: str) -> str:
    return AUTH_URL + "?" + urlencode({
        "client_id": config.google_client().client_id, "redirect_uri": redirect_uri,
        "response_type": "code", "scope": SCOPES, "access_type": "offline",
        # consent guarantees a refresh token; include_granted_scopes keeps sign-in scopes.
        "prompt": "consent", "include_granted_scopes": "true", "state": state,
    })


def exchange_code(code: str, redirect_uri: str) -> dict:
    resp = guarded(lambda: http.request("POST", TOKEN_URL, data={
        **config.google_client()._asdict(), "code": code,
        "redirect_uri": redirect_uri, "grant_type": "authorization_code"}))
    return tokens_from(resp, "Google")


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
        body["start"] = {"dateTime": utc_iso(event["start_time"]), "timeZone": "UTC"}
        body["end"] = {"dateTime": utc_iso(event["end_time"]), "timeZone": "UTC"}
    return body


class GoogleProvider(OAuthProvider):
    company = "Google"
    revoked = ("invalid_grant", "invalid_client", "unauthorized_client")
    revoked_message = "Google access was revoked or expired. Please reconnect your calendar."

    def _renewal(self):
        return TOKEN_URL, config.google_client()._asdict()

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
            raise ProviderError("Google doesn’t accept the saved login any more. Please reconnect your calendar.", "reauth",
                                needs_reauth=True, status=401)
        if code == 403 and reason not in RATE_LIMIT_REASONS:
            raise ProviderError(
                "Google didn’t grant permission to edit your calendar. Reconnect and keep the "
                "“View and edit events” permission ticked.", "scope", needs_reauth=True, status=403)
        if code in (404, 410):          # the caller knows whether 410 means "stale sync token"
            raise RemoteGone(status=code)
        if code in (409, 412):
            raise RemoteConflict(status=code)
        if code == 429 or code >= 500 or (code == 403 and reason in RATE_LIMIT_REASONS):
            raise ProviderError("Google is busy right now. We’ll retry shortly.", "rate_limited", retryable=True, status=code)
        raise ProviderError(f"Google rejected the request: {sanitize_error(message or reason or code, conn.access_token)}",
                            "bad_request", status=code)

    # -- pull ---------------------------------------------------------------
    def _list_all(self, conn: Connection, sync_token, window: Window):
        params = {"singleEvents": "true", "showDeleted": "true", "maxResults": 250}
        if sync_token:
            params["syncToken"] = sync_token
        else:
            params["timeMin"] = utc_iso(window.start)
            params["timeMax"] = utc_iso(window.end)
        events, next_token = [], None
        while True:
            try:
                data = self._request(conn, "GET", self._events_url(conn), params=params).json()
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
        def create(**more):
            return self._result(self._request(conn, "POST", self._events_url(conn), params={"sendUpdates": "none"},
                                              json={**_body(event), **more}).json())
        try:
            return create(id=event["creation_key"])
        except RemoteConflict:              # an event with this id exists
            there = self.fetch(conn, event["creation_key"])
            if there is None or there.deleted:              # deleted, and here the student undid that: an id is used up for good
                return create()
            return self.push_update(conn, {**event, "external_id": there.external_id, "etag": None})

    def push_update(self, conn, event):
        headers = {"If-Match": event["etag"]} if event.get("etag") else None
        body = _body(event)
        for edge in ("start", "end"):       # a PATCH is merged: without the nulls a whole day would keep its date next to a time
            body[edge] = {"date": None, "dateTime": None, "timeZone": None, **body[edge]}
        data = self._request(conn, "PATCH", self._events_url(conn, event["external_id"]),
                             params={"sendUpdates": "none"}, json=body, headers=headers).json()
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

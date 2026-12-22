"""Microsoft Outlook / 365 provider (Microsoft Graph).

Setup: register an app in Azure (Entra ID), add the redirect URI
`<APP_BASE_URL>/api/calendar/microsoft/callback`, grant delegated `Calendars.ReadWrite`,
`offline_access`, `User.Read`, then set MS_CLIENT_ID and MS_CLIENT_SECRET (optional MS_TENANT,
default "common"). With those unset the provider is reported as "not configured" and the UI
shows a setup hint instead of a broken button.

Pull uses calendarView *delta* queries: the first sync lists the window and stores the
@odata.deltaLink; later syncs replay only changes. An expired delta (410 / syncStateNotFound)
falls back to a full resync, exactly like Google's 410 handling.
"""
from __future__ import annotations

import base64
import hashlib
import os
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlencode

from timezones import parse_utc, utc_text

from .base import (Connection, Provider, ProviderError, PullResult, PushResult, RemoteConflict,
                   RemoteEvent, RemoteGone, SyncTokenExpired, all_day_bounds, guarded,
                   http, naive_utc, sanitize_error)

GRAPH = "https://graph.microsoft.com/v1.0"
SCOPES = "offline_access User.Read Calendars.ReadWrite"
REFRESH_SKEW = timedelta(seconds=120)
PREFER_READ = 'outlook.timezone="UTC", odata.maxpagesize=100, outlook.body-content-type="text"'
PREFER_WRITE = 'outlook.timezone="UTC"'
SETUP_HINT = ("Outlook sync isn't set up on this server. An admin needs to set MS_CLIENT_ID and "
              "MS_CLIENT_SECRET (Azure app registration).")


def configured() -> bool:
    return bool(os.environ.get("MS_CLIENT_ID") and os.environ.get("MS_CLIENT_SECRET"))


def _tenant() -> str:
    return os.environ.get("MS_TENANT", "").strip() or "common"


def _auth_url_base() -> str:
    return f"https://login.microsoftonline.com/{_tenant()}/oauth2/v2.0"


def pkce_pair():
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def authorization_url(state: str, redirect_uri: str, code_challenge: str) -> str:
    return _auth_url_base() + "/authorize?" + urlencode({
        "client_id": os.environ["MS_CLIENT_ID"], "response_type": "code", "redirect_uri": redirect_uri,
        "response_mode": "query", "scope": SCOPES, "state": state, "prompt": "select_account",
        "code_challenge": code_challenge, "code_challenge_method": "S256"})


def exchange_code(code: str, redirect_uri: str, verifier: str) -> dict:
    resp = guarded(lambda: http.request("POST", _auth_url_base() + "/token", data={
        "client_id": os.environ["MS_CLIENT_ID"], "client_secret": os.environ["MS_CLIENT_SECRET"],
        "code": code, "redirect_uri": redirect_uri, "grant_type": "authorization_code",
        "code_verifier": verifier, "scope": SCOPES}))
    if resp.status_code != 200:
        raise ProviderError("Microsoft didn't accept the sign-in. Please try connecting again.", "oauth", status=resp.status_code)
    return resp.json()


def account_label(access_token: str) -> str:
    try:
        resp = http.request("GET", f"{GRAPH}/me", params={"$select": "mail,userPrincipalName"},
                            headers={"Authorization": f"Bearer {access_token}"})
        if resp.status_code == 200:
            data = resp.json()
            return str(data.get("mail") or data.get("userPrincipalName") or "")[:200]
    except Exception:  # noqa: BLE001 - cosmetic only
        pass
    return ""


def _to_remote(item: dict) -> RemoteEvent:
    external_id = item["id"]
    if "@removed" in item or item.get("isCancelled"):
        return RemoteEvent(external_id=external_id, deleted=True, etag=item.get("@odata.etag"))
    start, end = item.get("start", {}), item.get("end", {})
    if item.get("isAllDay"):
        is_all_day = 1
        start_time = str(start.get("dateTime", ""))[:10]
        end_time = str(end.get("dateTime", ""))[:10] or start_time
    else:
        s, e = parse_utc(start.get("dateTime")), parse_utc(end.get("dateTime"))
        if s is None or e is None:
            return RemoteEvent(external_id=external_id, deleted=True)
        is_all_day, start_time, end_time = 0, utc_text(s), utc_text(e)       # Prefer header pins UTC
    return RemoteEvent(
        external_id=external_id, title=(item.get("subject") or "(No title)")[:255],
        description=((item.get("body") or {}).get("content") or "")[:2000],
        location=((item.get("location") or {}).get("displayName") or "")[:255],
        start_time=start_time, end_time=end_time, is_all_day=is_all_day,
        etag=item.get("@odata.etag"), modified_at=naive_utc(parse_utc(item.get("lastModifiedDateTime"))),
        category="Outlook",
        # showAs: free | tentative | busy | oof | workingElsewhere | unknown. Only "free" is free time.
        transparency="transparent" if str(item.get("showAs") or "").lower() == "free" else "opaque")


def _body(event: dict) -> dict:
    body = {"subject": event["title"], "body": {"contentType": "text", "content": event.get("description") or ""},
            "location": {"displayName": event.get("location") or ""}}
    if event.get("is_all_day"):
        start, end = all_day_bounds(event)
        body.update(isAllDay=True, start={"dateTime": f"{start}T00:00:00", "timeZone": "UTC"},
                    end={"dateTime": f"{end}T00:00:00", "timeZone": "UTC"})
    else:
        body.update(isAllDay=False,
                    start={"dateTime": event["start_time"].replace(" ", "T")[:19], "timeZone": "UTC"},
                    end={"dateTime": event["end_time"].replace(" ", "T")[:19], "timeZone": "UTC"})
    return body


class MicrosoftProvider(Provider):
    name = "microsoft"
    label = "Microsoft Outlook"
    supports_push = True

    def _refresh(self, conn: Connection) -> None:
        if not conn.refresh_token:
            raise ProviderError("Microsoft needs you to reconnect your calendar.", "reauth", needs_reauth=True)
        resp = guarded(lambda: http.request("POST", _auth_url_base() + "/token", data={
            "client_id": os.environ.get("MS_CLIENT_ID", ""), "client_secret": os.environ.get("MS_CLIENT_SECRET", ""),
            "refresh_token": conn.refresh_token, "grant_type": "refresh_token", "scope": SCOPES}))
        if resp.status_code == 200:
            data = resp.json()
            conn.access_token = data["access_token"]
            conn.token_expiry = naive_utc(datetime.now(timezone.utc) + timedelta(seconds=int(data.get("expires_in", 3600))))
            conn.refresh_token = data.get("refresh_token") or conn.refresh_token
            conn.granted_scope = data.get("scope") or conn.granted_scope
            if conn.save_tokens:
                conn.save_tokens(conn.access_token, conn.refresh_token, conn.token_expiry, conn.granted_scope)
            return
        try:
            reason = resp.json().get("error", "")
        except ValueError:
            reason = ""
        if resp.status_code in (400, 401) and reason in ("invalid_grant", "interaction_required", "invalid_client"):
            raise ProviderError("Microsoft access expired. Please reconnect your calendar.", "reauth",
                                needs_reauth=True, status=resp.status_code)
        raise ProviderError("Couldn't refresh the Microsoft sign-in right now.", "refresh_failed",
                            retryable=resp.status_code >= 500 or resp.status_code == 429, status=resp.status_code)

    def _ensure_token(self, conn):
        soon = datetime.now(timezone.utc).replace(tzinfo=None) + REFRESH_SKEW
        if not conn.access_token or (conn.token_expiry and conn.token_expiry <= soon):
            self._refresh(conn)

    def _request(self, conn, method, url, *, params=None, json=None, headers=None):
        self._ensure_token(conn)
        for attempt in (1, 2):
            merged = {"Authorization": f"Bearer {conn.access_token}", **(headers or {})}
            resp = guarded(lambda: http.request(method, url, params=params, json=json, headers=merged))
            if resp.status_code == 401 and attempt == 1:
                self._refresh(conn)
                continue
            break
        return self._classify(resp, conn)

    @staticmethod
    def _classify(resp, conn):
        code = resp.status_code
        if code < 300:
            return resp
        try:
            err = resp.json().get("error", {})
            err_code, message = err.get("code", ""), err.get("message", "")
        except (ValueError, AttributeError):
            err_code, message = "", ""
        if code == 401:
            raise ProviderError("Microsoft rejected the saved sign-in. Please reconnect your calendar.", "reauth", needs_reauth=True, status=401)
        if code == 403:
            raise ProviderError("Microsoft didn't grant permission to edit your calendar. Reconnect and allow calendar access.",
                                "scope", needs_reauth=True, status=403)
        if code == 410 or err_code in ("syncStateNotFound", "ResyncRequired"):
            raise SyncTokenExpired(status=code)
        if code == 404 or err_code == "ErrorItemNotFound":
            raise RemoteGone(status=404)
        if code == 412:
            raise RemoteConflict()
        if code == 429 or code >= 500:
            raise ProviderError("Microsoft is busy right now. We'll retry shortly.", "rate_limited", retryable=True, status=code)
        raise ProviderError(f"Microsoft rejected the request: {sanitize_error(message or err_code or code, conn.access_token)}",
                            "bad_request", status=code)

    @staticmethod
    def _calendar_path(conn):
        return "/me/calendar" if conn.external_calendar_id in ("", "primary") else f"/me/calendars/{quote(conn.external_calendar_id, safe='')}"

    # -- pull ---------------------------------------------------------------
    def _delta(self, conn, delta_link, window):
        if delta_link:
            url, params = delta_link, None
        else:
            url = f"{GRAPH}{self._calendar_path(conn)}/calendarView/delta"
            params = {"startDateTime": utc_text(window.start).replace(" ", "T") + "Z",
                      "endDateTime": utc_text(window.end).replace(" ", "T") + "Z"}
        events, token = [], None
        while url:
            data = self._request(conn, "GET", url, params=params, headers={"Prefer": PREFER_READ}).json()
            events.extend(_to_remote(i) for i in data.get("value", []))
            url, params = data.get("@odata.nextLink"), None
            token = data.get("@odata.deltaLink") or token
        return events, token

    def pull(self, conn, window):
        full = not conn.sync_token
        try:
            events, token = self._delta(conn, conn.sync_token, window)
        except SyncTokenExpired:
            full = True
            events, token = self._delta(conn, None, window)
        return PullResult(events=events, next_sync_token=token, full=full)

    # -- push ---------------------------------------------------------------
    @staticmethod
    def _result(data):
        return PushResult(external_id=data["id"], etag=data.get("@odata.etag"),
                          modified_at=naive_utc(parse_utc(data.get("lastModifiedDateTime"))))

    def push_create(self, conn, event):
        data = self._request(conn, "POST", f"{GRAPH}{self._calendar_path(conn)}/events",
                             json=_body(event), headers={"Prefer": PREFER_WRITE}).json()
        return self._result(data)

    def push_update(self, conn, event):
        headers = {"Prefer": PREFER_WRITE}
        if event.get("etag"):
            headers["If-Match"] = event["etag"]
        data = self._request(conn, "PATCH", f"{GRAPH}/me/events/{quote(event['external_id'], safe='')}",
                             json=_body(event), headers=headers).json()
        return self._result(data)

    def push_delete(self, conn, event):
        try:
            self._request(conn, "DELETE", f"{GRAPH}/me/events/{quote(event['external_id'], safe='')}")
        except RemoteGone:
            return

    def fetch(self, conn, external_id):
        try:
            data = self._request(conn, "GET", f"{GRAPH}/me/events/{quote(external_id, safe='')}",
                                 headers={"Prefer": PREFER_READ}).json()
            return _to_remote(data)
        except RemoteGone:
            return None



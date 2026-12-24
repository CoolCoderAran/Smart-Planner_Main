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

from urllib.parse import quote, urlencode

import config
from timezones import parse_utc, utc_iso, utc_text

from .base import (OAuthProvider, ProviderError, PullResult, PushResult, RemoteConflict,
                   RemoteEvent, RemoteGone, SyncTokenExpired, all_day_bounds, guarded,
                   http, naive_utc, sanitize_error, tokens_from)

GRAPH = "https://graph.microsoft.com/v1.0"
SCOPES = "offline_access User.Read Calendars.ReadWrite"
CREATION_KEY = "String {6f0a3c52-9d1e-4b7a-8c55-2e4f7b1d90a3} Name SyllabixCreationKey"         # a property of the event that only apps see
PREFER_READ = 'outlook.timezone="UTC", odata.maxpagesize=100, outlook.body-content-type="text"'
PREFER_WRITE = 'outlook.timezone="UTC"'
SETUP_HINT = ("Outlook sync isn't set up on this server. An admin needs to set MS_CLIENT_ID and "
              "MS_CLIENT_SECRET (Azure app registration).")


def _auth_url_base() -> str:
    return f"https://login.microsoftonline.com/{config.microsoft_tenant()}/oauth2/v2.0"


def authorization_url(state: str, redirect_uri: str, code_challenge: str) -> str:
    return _auth_url_base() + "/authorize?" + urlencode({
        "client_id": config.microsoft_client().client_id, "response_type": "code", "redirect_uri": redirect_uri,
        "response_mode": "query", "scope": SCOPES, "state": state, "prompt": "select_account",
        "code_challenge": code_challenge, "code_challenge_method": "S256"})


def exchange_code(code: str, redirect_uri: str, verifier: str) -> dict:
    resp = guarded(lambda: http.request("POST", _auth_url_base() + "/token", data={
        **config.microsoft_client()._asdict(), "code": code, "redirect_uri": redirect_uri, "grant_type": "authorization_code",
        "code_verifier": verifier, "scope": SCOPES}))
    return tokens_from(resp, "Microsoft")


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


class MicrosoftProvider(OAuthProvider):
    company = "Microsoft"
    revoked = ("invalid_grant", "interaction_required", "invalid_client")
    revoked_message = "Microsoft access expired. Please reconnect your calendar."

    def _renewal(self):
        return _auth_url_base() + "/token", {**config.microsoft_client()._asdict(), "scope": SCOPES}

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
            params = {"startDateTime": utc_iso(window.start), "endDateTime": utc_iso(window.end)}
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
        if event.get("sync_error"):         # an attempt failed, or was it only the answer that got lost?
            there = self._created(conn, event["creation_key"])
            if there:
                return self.push_update(conn, {**event, "external_id": there, "etag": None})
        data = self._request(conn, "POST", f"{GRAPH}{self._calendar_path(conn)}/events", headers={"Prefer": PREFER_WRITE}, json={
            **_body(event), "singleValueExtendedProperties": [{"id": CREATION_KEY, "value": event["creation_key"]}]}).json()
        return self._result(data)

    def _created(self, conn, key):
        """The id of the event that was created with this key, or None."""
        try:
            found = self._request(conn, "GET", f"{GRAPH}{self._calendar_path(conn)}/events", headers={"Prefer": PREFER_READ}, params={
                "$filter": f"singleValueExtendedProperties/Any(ep: ep/id eq '{CREATION_KEY}' and ep/value eq '{key}')", "$select": "id"}).json()
        except ProviderError as exc:
            if exc.retryable or exc.needs_reauth:
                raise
            return None                     # we can't look: better one copy too many than none
        return next((item["id"] for item in found.get("value", [])), None)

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

"""A small CalDAV client (RFC 4791) sufficient for iCloud: discovery, time-range query,
conditional PUT / DELETE.

Security
  * Basic auth with an Apple app-specific password. The password only ever lives in memory here;
    nothing in this module logs it, and error messages never include request URLs or headers.
  * Redirects are followed manually and only to the iCloud host family, so a hostile response
    can't bounce credentials to another server. (APPLE_CALDAV_ALLOW_HOSTS adds hosts for
    tests only.)
  * XML from the server is parsed with defusedxml.
"""
from __future__ import annotations

import os
from datetime import datetime, timezone
from urllib.parse import urljoin, urlsplit

import defusedxml.ElementTree as SafeET

from .base import ProviderError, RemoteConflict, RemoteGone, guarded, http

DEFAULT_BASE_URL = "https://caldav.icloud.com/"
NS = {"d": "DAV:", "c": "urn:ietf:params:xml:ns:caldav", "cs": "http://calendarserver.org/ns/"}
MAX_REDIRECTS = 5
XML_HEADERS = {"Content-Type": "application/xml; charset=utf-8"}


def base_url() -> str:
    return os.environ.get("APPLE_CALDAV_BASE_URL", "").strip() or DEFAULT_BASE_URL


def _host_allowed(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    if host == "icloud.com" or host.endswith(".icloud.com"):
        return True
    extra = [h.strip().lower() for h in os.environ.get("APPLE_CALDAV_ALLOW_HOSTS", "").split(",") if h.strip()]
    return host in extra


def _ts(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


class CalDAVClient:
    def __init__(self, username: str, password: str, root: str = None):
        self._auth = (username, password)
        self.root = root or base_url()

    # -- transport ------------------------------------------------------------
    def _request(self, method, url, *, body=None, headers=None):
        current = urljoin(self.root, url)
        for _ in range(MAX_REDIRECTS + 1):
            if not _host_allowed(current):
                raise ProviderError("Apple returned an unexpected server address; refusing to continue.", "bad_host")
            resp = guarded(lambda: http.request(method, current, data=body, headers=headers or {},
                                                auth=self._auth, allow_redirects=False))
            if resp.status_code in (301, 302, 307, 308):
                current = urljoin(current, resp.headers.get("Location", ""))
                continue
            return self._classify(resp)
        raise ProviderError("Apple redirected too many times.", "bad_host")

    @staticmethod
    def _classify(resp):
        code = resp.status_code
        if code < 300:
            return resp
        if code == 401:
            raise ProviderError("Apple rejected the Apple ID or app-specific password. Create an app-specific "
                                "password at appleid.apple.com and enter it here (not your normal password).",
                                "auth", needs_reauth=True, status=401)
        if code == 403:
            raise ProviderError("Apple denied access to this calendar.", "forbidden", needs_reauth=True, status=403)
        if code in (404, 410):
            raise RemoteGone(status=code)
        if code in (409, 412):
            raise RemoteConflict(status=code)
        if code == 429 or code >= 500:
            raise ProviderError("iCloud is busy right now. We'll retry shortly.", "rate_limited", retryable=True, status=code)
        raise ProviderError(f"iCloud rejected the request (HTTP {code}).", "bad_request", status=code)

    # -- parsing ---------------------------------------------------------------
    @staticmethod
    def _multistatus(resp):
        try:
            root = SafeET.fromstring(resp.content)
        except Exception:  # noqa: BLE001 - malformed/hostile XML
            raise ProviderError("iCloud sent a response we couldn't read.", "bad_response") from None
        out = []
        for r in root.findall("d:response", NS):
            href = (r.findtext("d:href", default="", namespaces=NS) or "").strip()
            props = {}
            for ps in r.findall("d:propstat", NS):
                status = ps.findtext("d:status", default="", namespaces=NS)
                if " 200 " in f" {status} ":
                    prop = ps.find("d:prop", NS)
                    if prop is not None:
                        props.update({el.tag: el for el in prop})
            out.append((href, props))
        return out

    @staticmethod
    def _href_in(props, tag):
        el = props.get(tag)
        return (el.findtext("d:href", default="", namespaces=NS) or "").strip() if el is not None else ""

    # -- discovery -------------------------------------------------------------
    def discover_calendars(self):
        """[(calendar_url, display_name)] for every VEVENT calendar on the account."""
        propfind = ('<?xml version="1.0"?><d:propfind xmlns:d="DAV:"><d:prop><d:current-user-principal/></d:prop></d:propfind>')
        resp = self._request("PROPFIND", "", body=propfind, headers={**XML_HEADERS, "Depth": "0"})
        principal = next((self._href_in(p, "{DAV:}current-user-principal") for _, p in self._multistatus(resp)
                          if self._href_in(p, "{DAV:}current-user-principal")), "")
        if not principal:
            raise ProviderError("Couldn't find your iCloud account's calendars.", "discovery")
        home_req = ('<?xml version="1.0"?><d:propfind xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
                    "<d:prop><c:calendar-home-set/></d:prop></d:propfind>")
        resp = self._request("PROPFIND", principal, body=home_req, headers={**XML_HEADERS, "Depth": "0"})
        home = next((self._href_in(p, "{%s}calendar-home-set" % NS["c"]) for _, p in self._multistatus(resp)
                     if self._href_in(p, "{%s}calendar-home-set" % NS["c"])), "")
        if not home:
            raise ProviderError("Couldn't find your iCloud calendar home.", "discovery")
        list_req = ('<?xml version="1.0"?><d:propfind xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
                    "<d:prop><d:resourcetype/><d:displayname/><c:supported-calendar-component-set/></d:prop></d:propfind>")
        resp = self._request("PROPFIND", home, body=list_req, headers={**XML_HEADERS, "Depth": "1"})
        home_url = urljoin(self.root, home)
        calendars = []
        for href, props in self._multistatus(resp):
            rtype = props.get("{DAV:}resourcetype")
            if rtype is None or rtype.find("c:calendar", NS) is None:
                continue
            comps = props.get("{%s}supported-calendar-component-set" % NS["c"])
            if comps is not None and not any(c.get("name") == "VEVENT" for c in comps.findall("c:comp", NS)):
                continue                                   # e.g. the Reminders list (VTODO only)
            name = (props["{DAV:}displayname"].text if "{DAV:}displayname" in props else "") or "Calendar"
            url = urljoin(home_url, href)
            if url.rstrip("/") == home_url.rstrip("/"):
                continue
            calendars.append((url, name.strip()[:120]))
        return calendars

    # -- events ----------------------------------------------------------------
    def query_events(self, calendar_url: str, start: datetime, end: datetime):
        """[(resource_url, etag, ics_text)] for events overlapping [start, end)."""
        body = ('<?xml version="1.0"?><c:calendar-query xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
                "<d:prop><d:getetag/><c:calendar-data/></d:prop><c:filter><c:comp-filter name=\"VCALENDAR\">"
                f'<c:comp-filter name="VEVENT"><c:time-range start="{_ts(start)}" end="{_ts(end)}"/></c:comp-filter>'
                "</c:comp-filter></c:filter></c:calendar-query>")
        resp = self._request("REPORT", calendar_url, body=body, headers={**XML_HEADERS, "Depth": "1"})
        items = []
        for href, props in self._multistatus(resp):
            data = props.get("{%s}calendar-data" % NS["c"])
            etag = props.get("{DAV:}getetag")
            if data is not None and data.text:
                items.append((urljoin(urljoin(self.root, calendar_url), href), (etag.text or "").strip() if etag is not None else None, data.text))
        return items

    def get(self, resource_url: str):
        resp = self._request("GET", resource_url)
        return resp.text, resp.headers.get("ETag")

    def put(self, resource_url: str, ics: bytes, *, etag=None, create=False):
        headers = {"Content-Type": "text/calendar; charset=utf-8"}
        if create:
            headers["If-None-Match"] = "*"
        elif etag:
            headers["If-Match"] = etag
        resp = self._request("PUT", resource_url, body=ics, headers=headers)
        new_etag = resp.headers.get("ETag")
        if not new_etag:                        # some servers omit it on PUT
            _, new_etag = self.get(resource_url)
        return new_etag

    def delete(self, resource_url: str, *, etag=None):
        self._request("DELETE", resource_url, headers={"If-Match": etag} if etag else {})



"""Fake calendar providers (Google Calendar API, Microsoft Graph, iCloud CalDAV) and builders.

Each fake implements ``request(method, url, **kw)`` and is installed with
``monkeypatch.setattr(base.http, "request", fake.request)`` so the real provider code, sync
engine and PostgreSQL rows are exercised without a network. ``FakeICloud`` used to exist twice
(tests/mc1_apple.py and a byte-for-byte copy in tests/mc1_apple_stub.py); there is one now.
"""
import re
from datetime import datetime, timezone
from itertools import count
from urllib.parse import parse_qs, unquote, urlparse
from uuid import uuid4

from support.fakes import FakeResp

RUN = uuid4().hex[:8]
_seq = count(1)


def unique_id(name):
    """google_event_id has a global unique index: keep remote ids unique across tests."""
    return f"{name}-{RUN}-{next(_seq)}"


# ---------------------------------------------------------------------------
# iCalendar builders
# ---------------------------------------------------------------------------

def vcal(*events, prodid="-//Canvas//EN"):
    return f"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:{prodid}\r\n" + "".join(events) + "END:VCALENDAR\r\n"


def vevent(uid, summary, start, end, extra=""):
    return (f"BEGIN:VEVENT\r\nUID:{uid}\r\nDTSTAMP:20261201T000000Z\r\nDTSTART:{start}\r\nDTEND:{end}\r\n"
            f"SUMMARY:{summary}\r\n{extra}END:VEVENT\r\n")


# ---------------------------------------------------------------------------
# Google Calendar API v3
# ---------------------------------------------------------------------------

GOOGLE_ACCESS, GOOGLE_REFRESH = "ya29.GOOD-ACCESS-TOKEN-0123456789", "1//GOOD-REFRESH-TOKEN-0123456789"


class FakeGoogle:
    def __init__(self):
        self.items, self.version, self.writes = {}, 0, []
        self.valid_access, self.valid_refresh = GOOGLE_ACCESS, GOOGLE_REFRESH
        self.expired_tokens, self.refreshes = set(), 0
        self.fail_write = None            # e.g. (403, "insufficientPermissions") / (500, "backendError")
        self.stale_tokens = set()         # sync tokens answering 410
        self.calls = []

    def _bump(self, item):
        self.version += 1
        item["_v"] = self.version
        item["etag"] = f'"etag{self.version}"'
        item["updated"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")

    def seed(self, gid, summary, start, end, **extra):
        item = {"id": gid, "status": "confirmed", "summary": summary, "start": {"dateTime": start},
                "end": {"dateTime": end}, **extra}
        self._bump(item)
        self.items[gid] = item
        return item

    def remote_edit(self, gid, **fields):
        self.items[gid].update(fields)
        self._bump(self.items[gid])

    def remote_cancel(self, gid):
        self.items[gid]["status"] = "cancelled"
        self._bump(self.items[gid])

    def remote_drop(self, gid):            # vanishes with no cancelled marker (only a full listing reveals it)
        self.items.pop(gid)

    @staticmethod
    def _clean(item):
        return {k: v for k, v in item.items() if k != "_v"}

    def request(self, method, url, params=None, json=None, headers=None, data=None, **kw):
        from calendar_providers import google as gp
        headers, params = headers or {}, params or {}
        self.calls.append((method, url))
        if "oauth2.googleapis.com/token" in url:
            if data.get("refresh_token") != self.valid_refresh:
                return FakeResp(400, {"error": "invalid_grant"})
            self.refreshes += 1
            self.valid_access = f"ya29.REFRESHED-{self.refreshes}-0123456789abcdef"
            self.expired_tokens.clear()
            return FakeResp(200, {"access_token": self.valid_access, "expires_in": 3599, "scope": gp.SCOPES})
        if headers.get("Authorization") != f"Bearer {self.valid_access}":
            return FakeResp(401, {"error": {"message": "Invalid Credentials"}})
        path = unquote(urlparse(url).path)
        m = re.search(r"/calendars/([^/]+)/events(?:/(.+))?$", path)
        assert m, url
        gid = m.group(2)
        if method == "GET" and not gid:
            tok = params.get("syncToken")
            if tok and tok in self.stale_tokens:
                return FakeResp(410, {"error": {"errors": [{"reason": "fullSyncRequired"}],
                                                "message": "Sync token is no longer valid, a full sync is required."}})
            if tok:
                since = int(tok.replace("tok", ""))
                items = [i for i in self.items.values() if i["_v"] > since]
            else:
                items = list(self.items.values())
            return FakeResp(200, {"items": [self._clean(i) for i in items], "nextSyncToken": f"tok{self.version}"})
        if method == "GET":
            if gid in self.items:
                return FakeResp(200, self._clean(self.items[gid]))
            return FakeResp(404, {"error": {"message": "nf"}})
        if self.fail_write:
            status, reason = self.fail_write
            return FakeResp(status, {"error": {"errors": [{"reason": reason}], "message": reason}})
        if method == "POST":
            self.writes.append(("POST", json))
            new_id = json.get("id") or f"g{len(self.writes)}{self.version}"
            if "id" in json and not re.fullmatch("[a-v0-9]{5,1024}", new_id):
                return FakeResp(400, {"error": {"errors": [{"reason": "invalid"}], "message": "Invalid resource id value."}})
            if new_id in self.items:                # for good, even if the event was deleted
                return FakeResp(409, {"error": {"errors": [{"reason": "duplicate"}], "message": "The requested identifier already exists."}})
            item = {"id": new_id, "status": "confirmed", "summary": json["summary"],
                    "description": json.get("description", ""), "location": json.get("location", ""),
                    "start": json["start"], "end": json["end"]}
            self._bump(item)
            self.items[new_id] = item
            return FakeResp(200, self._clean(item))
        if method == "PATCH":
            self.writes.append(("PATCH", json, headers.get("If-Match")))
            if gid not in self.items:
                return FakeResp(404, {"error": {"message": "nf"}})
            if headers.get("If-Match") and headers["If-Match"] != self.items[gid]["etag"]:
                return FakeResp(412, {"error": {"message": "precondition"}})
            # Patch semantics: ``start`` and ``end`` are merged into what is there, and null clears a field.
            times = {k: {f: v for f, v in {**self.items[gid][k], **json[k]}.items() if v is not None} for k in ("start", "end")}
            for name, value in times.items():
                if "date" in value and "dateTime" in value:
                    return FakeResp(400, {"error": {"errors": [{"reason": "invalid"}], "message": f"Invalid {name} time."}})
            self.items[gid].update({k: json[k] for k in ("summary", "description", "location")}, **times)
            self._bump(self.items[gid])
            return FakeResp(200, self._clean(self.items[gid]))
        if method == "DELETE":
            self.writes.append(("DELETE", gid))
            if gid not in self.items:
                return FakeResp(404, {"error": {"message": "nf"}})
            self.items[gid]["status"] = "cancelled"
            self._bump(self.items[gid])
            return FakeResp(204, None)
        raise AssertionError(f"unexpected {method} {url}")


class CooperativeGoogle:
    """Answers like a cooperative Google for the HTTP-route tests: OAuth code exchange (with a
    configurable granted scope), calendar metadata, and create/patch/delete that always work."""

    ACCESS, REFRESH = "ya29.ROUTE-ACCESS-0123456789abcdef", "1//ROUTE-REFRESH-0123456789abcdef"

    def __init__(self):
        from calendar_providers import google as gp
        self.calls, self.token_scope, self.items, self.seq = [], gp.SCOPES, {}, 0

    def request(self, method, url, params=None, json=None, headers=None, data=None, **kw):
        self.calls.append((method, url.split("?")[0], json))
        if "oauth2.googleapis.com/token" in url:
            return FakeResp(200, {"access_token": self.ACCESS, "refresh_token": self.REFRESH, "expires_in": 3599,
                                  "scope": self.token_scope})
        if url.endswith("/calendars/primary"):
            return FakeResp(200, {"id": "stu@example.com"})
        m = re.search(r"/events(?:/([^/?]+))?$", url)
        if method == "GET":
            return FakeResp(200, {"items": [], "nextSyncToken": "tok1"})
        if method == "POST":
            self.seq += 1
            gid = f"gx{self.seq}"
            self.items[gid] = 1
            return FakeResp(200, {"id": gid, "etag": f'"e{len(self.calls)}"', "updated": "2026-12-18T10:00:00.000Z"})
        if method == "PATCH":
            return FakeResp(200, {"id": m.group(1), "etag": f'"e{len(self.calls)}"', "updated": "2026-12-18T10:00:01.000Z"})
        if method == "DELETE":
            return FakeResp(204, None)
        raise AssertionError(f"unexpected {method} {url}")

    def writes(self):
        return [c for c in self.calls if c[0] in ("POST", "PATCH", "DELETE") and "oauth2" not in c[1]]


# ---------------------------------------------------------------------------
# Microsoft Graph
# ---------------------------------------------------------------------------

class FakeGraph:
    def __init__(self):
        self.items, self.version, self.writes, self.refreshes = {}, 0, [], 0
        self.access, self.refresh = "EwB-GOOD-ACCESS-0123456789", "M.R3-GOOD-REFRESH-0123456789"
        self.stale_delta, self.fail, self.fail_search = set(), None, None

    def _bump(self, it):
        self.version += 1
        it["_v"] = self.version
        it["@odata.etag"] = f'W/"v{self.version}"'
        it["lastModifiedDateTime"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.0000000Z")

    def seed(self, gid, subject, start, end, **kw):
        it = {"id": gid, "subject": subject, "body": {"content": kw.pop("body", "")}, "location": {"displayName": ""},
              "start": {"dateTime": start, "timeZone": "UTC"}, "end": {"dateTime": end, "timeZone": "UTC"},
              "isAllDay": False, **kw}
        self._bump(it)
        self.items[gid] = it
        return it

    def remove(self, gid):
        self.items[gid] = {"id": gid, "@removed": {}, "_v": self.version + 1}
        self.version += 1

    @staticmethod
    def _clean(it):
        return {k: v for k, v in it.items() if k != "_v"}

    def request(self, method, url, params=None, json=None, headers=None, data=None, **kw):
        from calendar_providers import microsoft as ms
        headers, params = headers or {}, params or {}
        if "login.microsoftonline.com" in url:
            if data.get("refresh_token") != self.refresh:
                return FakeResp(400, {"error": "invalid_grant"})
            self.refreshes += 1
            self.access = f"EwB-REFRESHED-{self.refreshes}-0123456789"
            return FakeResp(200, {"access_token": self.access, "refresh_token": "M.R3-ROTATED-0123456789ab",
                                  "expires_in": 3599, "scope": ms.SCOPES})
        if headers.get("Authorization") != f"Bearer {self.access}":
            return FakeResp(401, {"error": {"code": "InvalidAuthenticationToken"}})
        path = unquote(urlparse(url).path)
        if "calendarView/delta" in path or "delta" in url:
            tok = parse_qs(urlparse(url).query).get("$deltatoken", [None])[0]
            if tok in self.stale_delta:
                return FakeResp(410, {"error": {"code": "syncStateNotFound"}})
            since = int(tok.replace("d", "")) if tok else 0
            vals = [self._clean(i) if "@removed" not in i else {"id": i["id"], "@removed": {"reason": "deleted"}}
                    for i in self.items.values() if i["_v"] > since]
            return FakeResp(200, {"value": vals, "@odata.deltaLink":
                                  f"https://graph.microsoft.com/v1.0/me/calendar/calendarView/delta?$deltatoken=d{self.version}"})
        m = re.search(r"/me/events/(.+)$", path)
        if method == "GET" and "$filter" in params:
            if self.fail_search:
                return FakeResp(*self.fail_search)
            marks = re.fullmatch(r"singleValueExtendedProperties/Any\(ep: ep/id eq '([^']+)' and ep/value eq '([^']+)'\)", params["$filter"]).groups()
            return FakeResp(200, {"value": [{"id": i["id"]} for i in self.items.values()
                                            if any((p["id"], p["value"]) == marks for p in i.get("singleValueExtendedProperties", ()))]})
        if method == "GET":
            if m and m.group(1) in self.items:
                return FakeResp(200, self._clean(self.items[m.group(1)]))
            return FakeResp(404, {"error": {"code": "ErrorItemNotFound"}})
        if self.fail:
            return FakeResp(*self.fail)
        if method == "POST":
            self.writes.append(("POST", json))
            gid = f"AAMk{len(self.writes)}{self.version}"
            it = {"id": gid, **json}
            self._bump(it)
            self.items[gid] = it
            return FakeResp(201, self._clean(it))
        gid = m.group(1)
        if method == "PATCH":
            self.writes.append(("PATCH", json, headers.get("If-Match")))
            if gid not in self.items:
                return FakeResp(404, {"error": {"code": "ErrorItemNotFound"}})
            if headers.get("If-Match") and headers["If-Match"] != self.items[gid]["@odata.etag"]:
                return FakeResp(412, {"error": {"code": "ErrorIrresolvableConflict"}})
            self.items[gid].update(json)
            self._bump(self.items[gid])
            return FakeResp(200, self._clean(self.items[gid]))
        if method == "DELETE":
            self.writes.append(("DELETE", gid))
            self.remove(gid)
            return FakeResp(204, None)
        raise AssertionError(f"unexpected {method} {url}")


# ---------------------------------------------------------------------------
# Apple iCloud CalDAV
# ---------------------------------------------------------------------------

def multistatus(body):
    return f'<?xml version="1.0"?><d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">{body}</d:multistatus>'


def _ok(properties):
    return f"<d:propstat><d:prop>{properties}</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat>"


def prop(href, properties):
    """What a CalDAV server says about one address."""
    return f"<d:response><d:href>{href}</d:href>{_ok(properties)}</d:response>"


class FakeICloud:
    HOME, CAL = "/123/calendars/", "/123/calendars/home/"

    def __init__(self, apple_id, password):
        self.apple_id, self.password = apple_id, password
        self.res, self.n, self.calls, self.fail_put = {}, 0, [], None

    def add(self, uid, summary, start, end, extra=""):
        self.n += 1
        href = f"{self.CAL}{uid}.ics"
        self.res[href] = [vcal(vevent(uid, summary, start, end, extra), prodid="-//Apple//EN"), f'"E{self.n}"']
        return href

    def touch(self, href):
        """Someone else edited the resource (new etag)."""
        self.n += 1
        self.res[href][1] = f'"E{self.n}"'

    def request(self, method, url, data=None, headers=None, auth=None, allow_redirects=True, **kw):
        headers = headers or {}
        self.calls.append((method, url))
        assert auth[0] == self.apple_id, auth
        if auth[1] != self.password:
            return FakeResp(401, None, content=b"")
        path = unquote(urlparse(url).path)
        body = (data.decode() if isinstance(data, bytes) else data) or ""
        if method == "PROPFIND":
            if "current-user-principal" in body:
                return FakeResp(207, None, content=multistatus(
                    "<d:response><d:href>/</d:href>" + _ok("<d:current-user-principal><d:href>/123/principal/</d:href>"
                                                           "</d:current-user-principal>") + "</d:response>").encode())
            if "calendar-home-set" in body:
                return FakeResp(207, None, content=multistatus(
                    "<d:response><d:href>/123/principal/</d:href>" + _ok(
                        "<c:calendar-home-set><d:href>https://p01-caldav.icloud.com/123/calendars/</d:href>"
                        "</c:calendar-home-set>") + "</d:response>").encode())

            def cal(href, name, comps):
                return (f"<d:response><d:href>{href}</d:href>" + _ok(
                    f"<d:resourcetype><d:collection/><c:calendar/></d:resourcetype><d:displayname>{name}</d:displayname>"
                    f"<c:supported-calendar-component-set>{comps}</c:supported-calendar-component-set>") + "</d:response>")
            return FakeResp(207, None, content=multistatus(
                f"<d:response><d:href>{self.HOME}</d:href>" + _ok("<d:resourcetype><d:collection/></d:resourcetype>")
                + "</d:response>"
                + cal(self.CAL, "Home", '<c:comp name="VEVENT"/>') + cal("/123/calendars/reminders/", "Reminders", '<c:comp name="VTODO"/>')
                + "<d:response><d:href>/123/calendars/inbox/</d:href>" + _ok("<d:resourcetype><d:collection/></d:resourcetype>")
                + "</d:response>").encode())
        if method == "REPORT":
            items = "".join(f"<d:response><d:href>{h}</d:href>" + _ok(
                f"<d:getetag>{e}</d:getetag><c:calendar-data>{ics.replace('&', '&amp;')}</c:calendar-data>") + "</d:response>"
                for h, (ics, e) in self.res.items())
            return FakeResp(207, None, content=multistatus(items).encode())
        if method == "GET":
            if path in self.res:
                return FakeResp(200, None, headers={"ETag": self.res[path][1]}, content=self.res[path][0].encode())
            return FakeResp(404, None)
        if self.fail_put and method in ("PUT", "DELETE"):
            return FakeResp(*self.fail_put)
        if method == "PUT":
            exists = path in self.res
            if headers.get("If-None-Match") == "*" and exists:
                return FakeResp(412, None)
            if headers.get("If-Match") and (not exists or headers["If-Match"] != self.res[path][1]):
                return FakeResp(412, None)
            self.n += 1
            self.res[path] = [data.decode(), f'"E{self.n}"']
            return FakeResp(201 if not exists else 204, None, headers={"ETag": f'"E{self.n}"'})
        if method == "DELETE":
            if path not in self.res:
                return FakeResp(404, None)
            if headers.get("If-Match") and headers["If-Match"] != self.res[path][1]:
                return FakeResp(412, None)
            del self.res[path]
            return FakeResp(204, None)
        raise AssertionError(f"unexpected {method} {url}")


# ---------------------------------------------------------------------------
# Provider-agnostic outbox recorder (used by the AI x calendar suite)
# ---------------------------------------------------------------------------

class RecordingProvider:
    def __init__(self, name):
        self.name, self.calls, self.fail_delete = name, [], False

    def push_create(self, conn, event):
        from calendar_providers.base import PushResult
        ext = unique_id(f"{self.name}-ev")
        self.calls.append(("create", ext, event["start_time"]))
        return PushResult(external_id=ext, etag="e1")

    def push_update(self, conn, event):
        from calendar_providers.base import PushResult
        self.calls.append(("update", event["external_id"], event["start_time"]))
        return PushResult(external_id=event["external_id"], etag="e2")

    def push_delete(self, conn, event):
        from calendar_providers.base import ProviderError
        if self.fail_delete:
            raise ProviderError("Service busy", retryable=True)
        self.calls.append(("delete", event["external_id"], event["start_time"]))

    def fetch(self, conn, external_id):
        return None

    def ops(self):
        return [c[0] for c in self.calls]

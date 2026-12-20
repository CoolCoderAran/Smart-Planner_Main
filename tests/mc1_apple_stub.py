"""Shared fake iCloud CalDAV server for the MegaCycle 1 suites."""
from mc1_common import FakeResp
from urllib.parse import urlparse, unquote
def ms(body): return f'<?xml version="1.0"?><d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">{body}</d:multistatus>'
class FakeICloud:
    HOME, CAL = "/123/calendars/", "/123/calendars/home/"
    def __init__(self):
        self.res, self.n, self.calls, self.fail_put = {}, 0, [], None
    def add(self, uid, summary, start, end, extra=""):
        self.n += 1; href = f"{self.CAL}{uid}.ics"
        self.res[href] = [f"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Apple//EN\r\nBEGIN:VEVENT\r\nUID:{uid}\r\nDTSTAMP:20261201T000000Z\r\nDTSTART:{start}\r\nDTEND:{end}\r\nSUMMARY:{summary}\r\n{extra}END:VEVENT\r\nEND:VCALENDAR\r\n", f'"E{self.n}"']
        return href
    def request(self, method, url, data=None, headers=None, auth=None, allow_redirects=True, **kw):
        headers = headers or {}; self.calls.append((method, url))
        assert auth[0] == APPLE_ID, auth
        if auth[1] != APP_PW: return FakeResp(401, None, content=b"")
        path = unquote(urlparse(url).path)
        body = (data.decode() if isinstance(data, bytes) else data) or ""
        if method == "PROPFIND":
            if "current-user-principal" in body:
                return FakeResp(207, None, content=ms("<d:response><d:href>/</d:href><d:propstat><d:prop><d:current-user-principal><d:href>/123/principal/</d:href></d:current-user-principal></d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>").encode())
            if "calendar-home-set" in body:
                return FakeResp(207, None, content=ms("<d:response><d:href>/123/principal/</d:href><d:propstat><d:prop><c:calendar-home-set><d:href>https://p01-caldav.icloud.com/123/calendars/</d:href></c:calendar-home-set></d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>").encode())
            def cal(href, name, comps): return f'<d:response><d:href>{href}</d:href><d:propstat><d:prop><d:resourcetype><d:collection/><c:calendar/></d:resourcetype><d:displayname>{name}</d:displayname><c:supported-calendar-component-set>{comps}</c:supported-calendar-component-set></d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>'
            return FakeResp(207, None, content=ms(
                f'<d:response><d:href>{self.HOME}</d:href><d:propstat><d:prop><d:resourcetype><d:collection/></d:resourcetype></d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>'
                + cal(self.CAL, "Home", '<c:comp name="VEVENT"/>') + cal("/123/calendars/reminders/", "Reminders", '<c:comp name="VTODO"/>')
                + f'<d:response><d:href>/123/calendars/inbox/</d:href><d:propstat><d:prop><d:resourcetype><d:collection/></d:resourcetype></d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>').encode())
        if method == "REPORT":
            items = "".join(f'<d:response><d:href>{h}</d:href><d:propstat><d:prop><d:getetag>{e}</d:getetag><c:calendar-data>{ics.replace("&","&amp;")}</c:calendar-data></d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>' for h, (ics, e) in self.res.items())
            return FakeResp(207, None, content=ms(items).encode())
        if method == "GET":
            return FakeResp(200, None, headers={"ETag": self.res[path][1]}, content=self.res[path][0].encode()) if path in self.res else FakeResp(404, None)
        if self.fail_put and method in ("PUT", "DELETE"): return FakeResp(*self.fail_put)
        if method == "PUT":
            exists = path in self.res
            if headers.get("If-None-Match") == "*" and exists: return FakeResp(412, None)
            if headers.get("If-Match") and (not exists or headers["If-Match"] != self.res[path][1]): return FakeResp(412, None)
            self.n += 1; self.res[path] = [data.decode(), f'"E{self.n}"']; return FakeResp(201 if not exists else 204, None, headers={"ETag": f'"E{self.n}"'})
        if method == "DELETE":
            if path not in self.res: return FakeResp(404, None)
            if headers.get("If-Match") and headers["If-Match"] != self.res[path][1]: return FakeResp(412, None)
            del self.res[path]; return FakeResp(204, None)


def install(base, apple_id, password):
    global APPLE_ID, APP_PW
    APPLE_ID, APP_PW = apple_id, password
    fake = FakeICloud(); base.http.request = fake.request
    return fake



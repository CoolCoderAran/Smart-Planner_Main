"""MegaCycle 1: Apple iCloud over CalDAV (fake CalDAV server, real PostgreSQL)."""
import os, logging, io, re
from datetime import datetime, timezone, timedelta
from urllib.parse import urlparse, unquote
import base64
os.environ["APPLE_CALDAV_ALLOW_HOSTS"] = ""
from mc1_common import *
from calendar_providers import apple as ap, caldav_client
import icalendar

APPLE_ID, APP_PW = "student@icloud.com", "abcd-efgh-ijkl-mnop"
log_stream = io.StringIO(); handler = logging.StreamHandler(log_stream); logging.getLogger().addHandler(handler); logging.getLogger().setLevel(logging.DEBUG)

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

fake = FakeICloud(); base.http.request = fake.request
print("\n== connect: discovery validates the credentials ==")
cals = ap.discover(APPLE_ID, APP_PW)
check("discovers VEVENT calendars only (skips Reminders + non-calendar collections)", [n for _, n in cals] == ["Home"] and cals[0][0].endswith("/123/calendars/home/"), cals)
try: ap.discover(APPLE_ID, "wrong"); ok = False
except base.ProviderError as e: ok = e.code == "auth" and e.needs_reauth and "app-specific password" in e.message
check("wrong password -> clear 'use an app-specific password' error", ok)
uid = new_user("apple")
with app.app_context():
    cid = eng.create_connection(db.get_db(), uid, "apple", cals[0][0], display_name="Home", account_label=APPLE_ID,
                                credentials={"username": APPLE_ID, "password": APP_PW}, can_write=True)
row = one("SELECT * FROM calendar_connections WHERE id=%s", cid)
check("app-specific password + Apple ID encrypted at rest (not in any column)", APP_PW not in str(dict(row)) and APPLE_ID not in str(dict(row).get("credentials_enc")) and row["credentials_enc"].startswith("v1:") and json.loads(secret_box.decrypt(row["credentials_enc"]))["password"] == APP_PW)
with app.app_context(): pub = json.dumps(eng.list_connections(db.get_db(), uid))
check("never returned by the API", APP_PW not in pub and "credentials" not in pub)
def sync():
    with app.app_context(): return eng.sync_connection(db.get_db(), uid, cid, "manual")
def change(eid, op):
    with app.app_context(): c = db.get_db(); r = eng.after_local_change(c, uid, eid, op); c.commit(); return r
def push():
    with app.app_context(): return eng.push_pending(db.get_db(), uid)

print("\n== pull ==")
SOON = (datetime.now(timezone.utc) + timedelta(days=4)).strftime("%Y%m%d")
h1 = fake.add("rem-1@icloud", "iCloud dentist", f"{SOON}T150000Z", f"{SOON}T160000Z")
h2 = fake.add("rem-2@icloud", "Weekly class", f"{SOON}T130000Z", f"{SOON}T135000Z", "RRULE:FREQ=WEEKLY;COUNT=3\r\n")
r = sync()
check("events imported (recurring series expanded read-only)", r["status"] == "ok" and r["pulled"] == 4, r)
single = one("SELECT * FROM events WHERE user_id=%s AND title='iCloud dentist'", uid)
check("single event: external_id = resource URL, etag from CalDAV", single["external_id"].endswith("rem-1@icloud.ics") and single["etag"] == fake.res[h1][1] and single["provider"] == "apple" and single["is_sample"] is False)
check("recurring instances keep '#' ids (read-only)", q("SELECT 1 FROM events WHERE user_id=%s AND title='Weekly class' AND external_id LIKE '%%#%%'", uid).__len__() == 3)
n = len(fake.calls); r = sync()
check("unchanged resources -> nothing pulled (etag echo)", r["pulled"] == 0)
fake.res[h1][0] = fake.res[h1][0].replace("iCloud dentist", "iCloud dentist (moved)"); fake.n += 1; fake.res[h1][1] = f'"E{fake.n}"'
check("remote edit detected by etag", sync()["pulled"] == 1 and one("SELECT title FROM events WHERE id=%s", single["id"])["title"] == "iCloud dentist (moved)")
del fake.res[h1]; r = sync()
check("resource missing from the listing -> deleted locally (full listing semantic)", r["deleted"] == 1 and one("SELECT is_deleted d FROM events WHERE id=%s", single["id"])["d"] == 1)

print("\n== push: conditional PUT / DELETE ==")
e1 = add_event(uid, "Study session", "2027-01-05 15:00:00", "2027-01-05 16:00:00", desc="Calc", loc="Lib"); change(e1, "create"); push()
r = ev(e1)
check("create: PUT with If-None-Match:* to a new .ics resource; etag stored", r["provider"] == "apple" and r["external_id"].startswith("https://") and r["external_id"].endswith(".ics") and r["etag"] and r["sync_status"] == "synced")
stored = fake.res[urlparse(r["external_id"]).path][0]
vev = icalendar.Calendar.from_ical(stored).walk("VEVENT")[0]
check("the PUT body is a valid VEVENT with our fields", str(vev["SUMMARY"]) == "Study session" and str(vev["LOCATION"]) == "Lib" and str(vev["DESCRIPTION"]) == "Calc")
fake.res[urlparse(r["external_id"]).path][0] = stored.replace("END:VEVENT", "X-CUSTOM-PROP:keep-me\r\nEND:VEVENT")
q("UPDATE events SET title='Study session (long)', end_time='2027-01-05 17:00:00' WHERE id=%s", e1); change(e1, "update"); push()
path = urlparse(ev(e1)["external_id"]).path; v2 = icalendar.Calendar.from_ical(fake.res[path][0]).walk("VEVENT")[0]
check("update: GET-modify-PUT preserves properties we don't manage", str(v2["SUMMARY"]) == "Study session (long)" and str(v2.get("X-CUSTOM-PROP")) == "keep-me" and int(v2["SEQUENCE"]) >= 1)
fake.n += 1; fake.res[path][1] = f'"E{fake.n}"'                      # someone else edited it on their iPhone
q("UPDATE events SET title='My newer edit', sync_status='pending', local_modified_at=now() at time zone 'utc' WHERE id=%s", e1); push()
check("stale etag -> 412 -> resolved by last-write-wins (local newer is delivered)", ev(e1)["sync_status"] in ("synced", "conflict") and "My newer edit" in fake.res[path][0], (ev(e1)["sync_status"], ev(e1)["sync_error"]))
n_before = len(fake.res); q("UPDATE events SET is_deleted=1 WHERE id=%s", e1); change(e1, "delete"); push()
check("delete: conditional DELETE + tombstone", len(fake.res) == n_before - 1 and ev(e1)["is_deleted"] == 1 and ev(e1)["sync_status"] == "synced")
inst = one("SELECT id FROM events WHERE user_id=%s AND title='Weekly class' ORDER BY id LIMIT 1", uid)["id"]
q("UPDATE events SET title='My renamed class' WHERE id=%s", inst); change(inst, "update"); push()
check("edits to a recurring instance stay local (never corrupt the series)", ev(inst)["sync_status"] == "local" and "Weekly class" in fake.res[h2][0] and "My renamed" not in fake.res[h2][0])

print("\n== errors + secrecy ==")
fake.fail_put = (503, None); e2 = add_event(uid, "Retry me", "2027-01-06 10:00:00", "2027-01-06 11:00:00"); change(e2, "create"); push()
check("iCloud 503 -> stays queued, no reauth", ev(e2)["sync_status"] == "pending" and one("SELECT status FROM calendar_connections WHERE id=%s", cid)["status"] != "needs_reauth")
fake.fail_put = None; push(); check("...delivered once iCloud recovers", ev(e2)["sync_status"] == "synced")
q("UPDATE calendar_connections SET credentials_enc=%s WHERE id=%s", secret_box.encrypt(json.dumps({"username": APPLE_ID, "password": "wrong"})), cid)
r = sync(); c = one("SELECT status, last_error FROM calendar_connections WHERE id=%s", cid)
check("password revoked at Apple -> needs_reauth with guidance", c["status"] == "needs_reauth" and "app-specific" in c["last_error"].lower())
caldav_client.os.environ["APPLE_CALDAV_BASE_URL"] = ""
class Evil(FakeICloud):
    def request(self, method, url, **kw):
        if method == "PROPFIND": return FakeResp(302, None, headers={"Location": "https://evil.example/steal"})
        return super().request(method, url, **kw)
base.http.request = Evil().request
try: ap.discover(APPLE_ID, APP_PW); ok = False
except base.ProviderError as e: ok = e.code == "bad_host"
check("a redirect off *.icloud.com is refused (credentials never forwarded)", ok)
all_logs = log_stream.getvalue(); history = json.dumps([dict(r) for r in q("SELECT error FROM sync_history WHERE user_id=%s", uid)], default=str)
check("app-specific password appears in NO log line, history row, or stored error", APP_PW not in all_logs and APP_PW not in history and APP_PW not in str(one("SELECT last_error FROM calendar_connections WHERE id=%s", cid)))
cleanup(); summary()



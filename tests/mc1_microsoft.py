"""MegaCycle 1: Microsoft Graph provider (fake Graph, real PostgreSQL)."""
import os, re
from datetime import datetime, timezone
from urllib.parse import urlparse, unquote, parse_qs
os.environ.pop("MS_CLIENT_ID", None); os.environ.pop("MS_CLIENT_SECRET", None)
from mc1_common import *
from calendar_providers import microsoft as ms

print("\n== not configured: hidden with a clear setup hint ==")
av = {p["id"]: p for p in eng.provider_availability()}
check("unset MS_CLIENT_ID/SECRET -> configured False + setup hint naming the variables", av["microsoft"]["configured"] is False and "MS_CLIENT_ID" in av["microsoft"]["setup_hint"] and "MS_CLIENT_SECRET" in av["microsoft"]["setup_hint"])
os.environ.update(MS_CLIENT_ID="msid", MS_CLIENT_SECRET="mssecret")
check("set -> configured, no hint", {p["id"]: p for p in eng.provider_availability()}["microsoft"]["configured"] is True)
v, ch = ms.pkce_pair(); url = ms.authorization_url("STATE123", "https://sp.example.com/api/calendar/microsoft/callback", ch); qs = parse_qs(urlparse(url).query)
check("auth URL: PKCE S256 + state + Calendars.ReadWrite + offline_access", qs["code_challenge_method"] == ["S256"] and qs["state"] == ["STATE123"] and "Calendars.ReadWrite" in qs["scope"][0] and "offline_access" in qs["scope"][0] and "client_secret" not in url)

class FakeGraph:
    def __init__(self):
        self.items, self.version, self.writes, self.refreshes = {}, 0, [], 0
        self.access, self.refresh = "EwB-GOOD-ACCESS-0123456789", "M.R3-GOOD-REFRESH-0123456789"
        self.stale_delta, self.fail = set(), None
    def _bump(self, it):
        self.version += 1; it["_v"] = self.version; it["@odata.etag"] = f'W/"v{self.version}"'
        it["lastModifiedDateTime"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.0000000Z")
    def seed(self, gid, subject, start, end, **kw):
        it = {"id": gid, "subject": subject, "body": {"content": kw.pop("body", "")}, "location": {"displayName": ""},
              "start": {"dateTime": start, "timeZone": "UTC"}, "end": {"dateTime": end, "timeZone": "UTC"}, "isAllDay": False, **kw}
        self._bump(it); self.items[gid] = it; return it
    def clean(self, it): return {k: v for k, v in it.items() if k != "_v"}
    def request(self, method, url, params=None, json=None, headers=None, data=None, **kw):
        headers, params = headers or {}, params or {}
        if "login.microsoftonline.com" in url:
            if data.get("refresh_token") != self.refresh: return FakeResp(400, {"error": "invalid_grant"})
            self.refreshes += 1; self.access = f"EwB-REFRESHED-{self.refreshes}-0123456789"
            return FakeResp(200, {"access_token": self.access, "refresh_token": "M.R3-ROTATED-0123456789ab", "expires_in": 3599, "scope": ms.SCOPES})
        if headers.get("Authorization") != f"Bearer {self.access}": return FakeResp(401, {"error": {"code": "InvalidAuthenticationToken"}})
        path = unquote(urlparse(url).path)
        if "calendarView/delta" in path or "delta" in url:
            tok = parse_qs(urlparse(url).query).get("$deltatoken", [None])[0]
            if tok in self.stale_delta: return FakeResp(410, {"error": {"code": "syncStateNotFound"}})
            since = int(tok.replace("d", "")) if tok else 0
            vals = [self.clean(i) if "@removed" not in i else {"id": i["id"], "@removed": {"reason": "deleted"}} for i in self.items.values() if i["_v"] > since]
            return FakeResp(200, {"value": vals, "@odata.deltaLink": f"https://graph.microsoft.com/v1.0/me/calendar/calendarView/delta?$deltatoken=d{self.version}"})
        m = re.search(r"/me/events/(.+)$", path)
        if method == "GET": return FakeResp(200, self.clean(self.items[m.group(1)])) if m and m.group(1) in self.items else FakeResp(404, {"error": {"code": "ErrorItemNotFound"}})
        if self.fail: return FakeResp(*self.fail)
        if method == "POST":
            self.writes.append(("POST", json)); gid = f"AAMk{len(self.writes)}{self.version}"
            it = {"id": gid, **json}; self._bump(it); self.items[gid] = it; return FakeResp(201, self.clean(it))
        gid = m.group(1)
        if method == "PATCH":
            self.writes.append(("PATCH", json, headers.get("If-Match")))
            if headers.get("If-Match") and headers["If-Match"] != self.items[gid]["@odata.etag"]: return FakeResp(412, {"error": {"code": "ErrorIrresolvableConflict"}})
            self.items[gid].update(json); self._bump(self.items[gid]); return FakeResp(200, self.clean(self.items[gid]))
        if method == "DELETE":
            self.writes.append(("DELETE", gid)); self.items[gid] = {"id": gid, "@removed": {}, "_v": self.version + 1}; self.version += 1; return FakeResp(204, None)

fake = FakeGraph(); base.http.request = fake.request
uid = new_user("ms")
with app.app_context():
    cid = eng.create_connection(db.get_db(), uid, "microsoft", "primary", display_name="Outlook", account_label="s@school.edu",
                                access_token=fake.access, refresh_token=fake.refresh, expires_in=3600, scope=ms.SCOPES, can_write=True)
def sync():
    with app.app_context(): return eng.sync_connection(db.get_db(), uid, cid, "manual")
def change(eid, op):
    with app.app_context(): c = db.get_db(); r = eng.after_local_change(c, uid, eid, op); c.commit(); return r
def push():
    with app.app_context(): return eng.push_pending(db.get_db(), uid)

print("\n== outbound ==")
e1 = add_event(uid, "Advising", "2027-01-05 15:00:00", "2027-01-05 15:30:00", desc="bring transcript", loc="Admin 2"); change(e1, "create"); push()
w = [x for x in fake.writes if x[0] == "POST"]
check("POST carries subject/body/location/UTC start+end", w and w[0][1]["subject"] == "Advising" and w[0][1]["location"]["displayName"] == "Admin 2" and w[0][1]["start"] == {"dateTime": "2027-01-05T15:00:00", "timeZone": "UTC"} and w[0][1]["isAllDay"] is False)
r = ev(e1); check("external_id/etag/provider written back", r["provider"] == "microsoft" and r["external_id"] and r["etag"].startswith('W/"') and r["sync_status"] == "synced")
q("UPDATE events SET title='Advising (moved)' WHERE id=%s", e1); change(e1, "update"); push()
check("PATCH with If-Match", fake.writes[-1][0] == "PATCH" and fake.writes[-1][2] and fake.writes[-1][1]["subject"] == "Advising (moved)")
ad = add_event(uid, "Reading week", "2027-01-18", "2027-01-19", all_day=1); change(ad, "create"); push()
check("all-day -> isAllDay with midnight bounds, end exclusive", [x for x in fake.writes if x[0] == "POST"][-1][1]["isAllDay"] is True and [x for x in fake.writes if x[0] == "POST"][-1][1]["end"]["dateTime"] == "2027-01-19T00:00:00")
n = len(fake.writes); sync(); sync()
check("no ping-pong: syncs after a push write nothing", len(fake.writes) == n and q("SELECT 1 FROM events WHERE user_id=%s AND sync_status='pending'", uid) == [])
q("UPDATE events SET is_deleted=1 WHERE id=%s", e1); change(e1, "delete"); push()
check("local delete -> Graph DELETE + tombstone", fake.writes[-1][0] == "DELETE" and ev(e1)["is_deleted"] == 1 and ev(e1)["sync_status"] == "synced")

print("\n== inbound: delta ==")
fake.seed("R1", "From Outlook", "2027-01-06T14:00:00.0000000", "2027-01-06T15:00:00.0000000", body="hi")
r1 = sync(); tok = one("SELECT sync_token FROM calendar_connections WHERE id=%s", cid)["sync_token"]
imp = one("SELECT * FROM events WHERE user_id=%s AND external_id='R1'", uid)
check("full delta imports; 7-digit fractional seconds parsed; deltaLink stored", r1["pulled"] >= 1 and imp["start_time"] == "2027-01-06 14:00:00" and tok and "deltatoken" in tok, tok)
check("Graph events do NOT create planner tasks (only Google keeps that legacy behaviour)", one("SELECT COUNT(*) n FROM planner_tasks WHERE user_id=%s", uid)["n"] == 0)
fake.items["R1"]["subject"] = "From Outlook (edited)"; fake._bump(fake.items["R1"]); r2 = sync()
check("incremental delta applies only the change", r2["pulled"] == 1 and one("SELECT title FROM events WHERE user_id=%s AND external_id='R1'", uid)["title"] == "From Outlook (edited)")
fake.items["R1"] = {"id": "R1", "@removed": {}, "_v": fake.version + 1}; fake.version += 1; r3 = sync()
check("@removed deletes locally", r3["deleted"] == 1 and one("SELECT is_deleted d FROM events WHERE user_id=%s AND external_id='R1'", uid)["d"] == 1)
fake.stale_delta.add(f"d{fake.version}"); fake.seed("R2", "After resync", "2027-01-07T10:00:00.0000000", "2027-01-07T11:00:00.0000000")
tok_before = one("SELECT sync_token FROM calendar_connections WHERE id=%s", cid)["sync_token"]; r4 = sync()
check("expired delta (410/syncStateNotFound) -> full resync", r4["status"] == "ok" and one("SELECT COUNT(*) n FROM events WHERE user_id=%s AND external_id='R2'", uid)["n"] == 1 and one("SELECT sync_token FROM calendar_connections WHERE id=%s", cid)["sync_token"] != tok_before)

print("\n== auth + errors ==")
fake.access = "EwB-ROTATED-SERVERSIDE-0123456789"; refreshes = fake.refreshes
e2 = add_event(uid, "After 401", "2027-01-08 10:00:00", "2027-01-08 11:00:00"); change(e2, "create"); push()
check("401 -> silent refresh -> retry; refresh token rotation persisted", fake.refreshes == refreshes + 1 and ev(e2)["sync_status"] == "synced" and secret_box.decrypt(one("SELECT refresh_token_enc FROM calendar_connections WHERE id=%s", cid)["refresh_token_enc"]) == "M.R3-ROTATED-0123456789ab")
fake.fail = (429, {"error": {"code": "TooManyRequests"}}); e3 = add_event(uid, "Throttled", "2027-01-09 10:00:00", "2027-01-09 11:00:00"); change(e3, "create"); push()
check("429 -> stays queued, no reauth", ev(e3)["sync_status"] == "pending" and one("SELECT status FROM calendar_connections WHERE id=%s", cid)["status"] != "needs_reauth")
fake.fail = (403, {"error": {"code": "ErrorAccessDenied"}}); push()
c = one("SELECT status, can_write, last_error FROM calendar_connections WHERE id=%s", cid)
check("403 -> needs_reauth + can_write False + clear message", c["status"] == "needs_reauth" and c["can_write"] is False and "permission" in c["last_error"].lower(), dict(c))
check("no token text in stored errors", "EwB" not in str(c["last_error"]) and "M.R3" not in str(c["last_error"]))
cleanup(); summary()



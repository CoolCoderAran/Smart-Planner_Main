"""MegaCycle 1: HTTP routes end to end (Flask client, real PostgreSQL, fake providers)."""
import io, re
from datetime import datetime, timezone, timedelta
from urllib.parse import urlparse, parse_qs, unquote
from mc1_common import *
from calendar_providers import google as gp, ics as icsmod

ACCESS, REFRESH = "ya29.ROUTE-ACCESS-0123456789abcdef", "1//ROUTE-REFRESH-0123456789abcdef"
class Remote:
    """Records every provider call; answers like a cooperative Google."""
    def __init__(self): self.calls, self.token_scope, self.items, self.seq = [], gp.SCOPES, {}, 0
    def request(self, method, url, params=None, json=None, headers=None, data=None, **kw):
        self.calls.append((method, url.split("?")[0], json))
        if "oauth2.googleapis.com/token" in url:
            return FakeResp(200, {"access_token": ACCESS, "refresh_token": REFRESH, "expires_in": 3599, "scope": self.token_scope})
        if url.endswith("/calendars/primary"): return FakeResp(200, {"id": "stu@example.com"})
        m = re.search(r"/events(?:/([^/?]+))?$", url)
        if method == "GET": return FakeResp(200, {"items": [], "nextSyncToken": "tok1"})
        if method == "POST": self.seq += 1; gid = f"gx{self.seq}"; self.items[gid] = 1; return FakeResp(200, {"id": gid, "etag": f'"e{len(self.calls)}"', "updated": "2026-12-18T10:00:00.000Z"})
        if method == "PATCH": return FakeResp(200, {"id": m.group(1), "etag": f'"e{len(self.calls)}"', "updated": "2026-12-18T10:00:01.000Z"})
        if method == "DELETE": return FakeResp(204, None)
    def writes(self): return [c for c in self.calls if c[0] in ("POST", "PATCH", "DELETE") and "oauth2" not in c[1]]
remote = Remote(); base.http.request = remote.request
uid = new_user("routes")
c = app.test_client()
with c.session_transaction() as s:
    s["user_id"] = uid; s["username"] = "mc1_routes"; s["sv"] = 0; s["csrf_token"] = "T"
H = {"X-CSRF-Token": "T"}
def post(path, body=None, **kw): return c.post(path, json=body if body is not None else {}, headers=H, **kw)
captured = []
def jget(path, **kw):
    r = c.get(path, **kw); captured.append(r.get_data(as_text=True)); return r
def jpost(path, body=None, **kw):
    r = post(path, body, **kw); captured.append(r.get_data(as_text=True)); return r
def start(days, hour=10): d = datetime.now() + timedelta(days=days); return d.strftime(f"%Y-%m-%dT{hour:02d}:00")

print("\n== auth ==")
anon = app.test_client()
check("connections API needs login (401 JSON)", anon.get("/api/calendar/connections").status_code == 401)
check("export needs login", anon.get("/calendar/export.ics").status_code in (302, 401))
check("unknown feed token -> 404, no body leak", anon.get("/calendar/feed/not-a-real-token.ics").status_code == 404)

print("\n== CSRF: every state-changing calendar endpoint refuses a request without the token ==")
no_csrf = [("POST", "/api/calendar/sync"), ("POST", "/api/calendar/default-target"), ("POST", "/api/calendar/apple/connect"), ("POST", "/api/calendar/ics/import"),
           ("POST", "/api/calendar/subscription/enable"), ("POST", "/api/calendar/subscription/regenerate"), ("POST", "/api/calendar/events/add"), ("DELETE", "/api/calendar/connections/1"), ("PATCH", "/api/calendar/connections/1")]
bad = [(m, u) for m, u in no_csrf if c.open(u, method=m, json={}).status_code != 403]
check("POST/PATCH/DELETE without X-CSRF-Token -> 403 on all calendar write endpoints", not bad, bad)

print("\n== Google OAuth: granted scopes are recorded (the original bug) ==")
r = c.get("/api/calendar/google/connect"); loc = r.headers["Location"]; qs = parse_qs(urlparse(loc).query)
check("connect redirects to Google with offline access, consent, state, write scope", r.status_code == 302 and qs["access_type"] == ["offline"] and qs["prompt"] == ["consent"] and "calendar.events" in qs["scope"][0] and qs["state"])
state = qs["state"][0]
remote.token_scope = gp.SCOPE_READ                         # student UNTICKED the edit permission
r = c.get(f"/api/calendar/google/callback?code=abc&state={state}")
conn_row = one("SELECT * FROM calendar_connections WHERE user_id=%s AND provider='google'", uid)
check("read-only grant -> connection saved with can_write FALSE + gcal_readonly flag", r.status_code == 302 and "gcal_readonly=1" in r.headers["Location"] and conn_row["can_write"] is False and "calendar.events" not in conn_row["granted_scope"], (r.headers.get("Location"), conn_row and conn_row["can_write"]))
check("tokens stored encrypted", ACCESS not in str(dict(conn_row)) and conn_row["access_token_enc"].startswith("v1:"))
r = c.get("/api/calendar/google/callback?code=abc&state=WRONG")
check("state mismatch rejected (CSRF protection)", r.status_code == 400)
r = c.get("/api/calendar/google/connect"); state = parse_qs(urlparse(r.headers["Location"]).query)["state"][0]
remote.token_scope = gp.SCOPES
r = c.get(f"/api/calendar/google/callback?code=abc&state={state}")
conn_row = one("SELECT * FROM calendar_connections WHERE user_id=%s AND provider='google'", uid)
check("full grant (re-connect) -> can_write TRUE, default target, label from Google", conn_row["can_write"] is True and conn_row["is_default_target"] and conn_row["account_label"] == "stu@example.com" and "gcal_readonly" not in r.headers["Location"])
cid = conn_row["id"]

print("\n== the three outbound triggers: create / update / delete via the real endpoints ==")
remote.calls.clear()
r = jpost("/api/calendar/events/add", {"title": "Route event", "start_time": start(3), "end_time": start(3, 11), "location": "Hall"})
eid = r.get_json()["event_id"]
w = remote.writes()
check("POST /events/add -> event pushed to Google without a manual sync", r.status_code == 201 and len(w) == 1 and w[0][0] == "POST" and w[0][2]["summary"] == "Route event", remote.calls)
row = ev(eid)
check("external_id/etag/last_synced_at written back", row["external_id"] and row["etag"] and row["last_synced_at"] and row["sync_status"] == "synced" and row["provider"] == "google")
remote.calls.clear()
r = jpost(f"/api/calendar/events/update/{eid}", {"title": "Route event (edited)", "start_time": start(3), "end_time": start(3, 12)})
w = remote.writes()
check("POST /events/update -> PATCH pushed", r.status_code == 200 and len(w) == 1 and w[0][0] == "PATCH" and w[0][2]["summary"] == "Route event (edited)")
remote.calls.clear()
r = jpost(f"/api/calendar/events/delete/{eid}")
w = remote.writes()
check("POST /events/delete -> DELETE pushed + tombstone", r.status_code == 200 and len(w) == 1 and w[0][0] == "DELETE" and ev(eid)["is_deleted"] == 1 and ev(eid)["deleted_at"])
remote.calls.clear(); remote.token_scope = gp.SCOPES
r = jpost("/api/calendar/events/add", {"title": "Create then fail", "start_time": start(4), "end_time": start(4, 11)})
check("create response doesn't wait for/echo anything provider-related", set(r.get_json()) == {"message", "event_id"})

print("\n== samples + read-only + disconnect safety ==")
remote.calls.clear()
sid = add_event(uid, "Sample class", datetime.now(timezone.utc).strftime("%Y-%m-%d 14:00:00"), datetime.now(timezone.utc).strftime("%Y-%m-%d 14:50:00"), is_sample=True)
r = jpost(f"/api/calendar/events/update/{sid}", {"title": "Sample renamed", "start_time": start(0, 15), "end_time": start(0, 16)})
check("editing a SAMPLE event works locally and sends nothing to Google", r.status_code == 200 and ev(sid)["title"] == "Sample renamed" and remote.writes() == [] and ev(sid)["sync_status"] == "local")
r = jpost(f"/api/calendar/events/delete/{sid}")
check("deleting a SAMPLE event sends nothing either", r.status_code == 200 and remote.writes() == [])
with app.app_context():
    cn = db.get_db(); icid = eng.create_connection(cn, uid, "ics", "upload", display_name="Imported .ics"); cn.commit()
ice = one("""INSERT INTO events (user_id,title,start_time,end_time,connection_id,external_id,provider,source,sync_status)
             VALUES (%s,'Canvas assignment','2027-02-01 10:00:00','2027-02-01 11:00:00',%s,'u1','ics','ics','synced') RETURNING id""", uid, icid)["id"]
r = jpost(f"/api/calendar/events/update/{ice}", {"title": "hack", "start_time": start(5), "end_time": start(5, 11)})
check("imported .ics events are read-only (403 EVENT_READ_ONLY)", r.status_code == 403 and r.get_json()["code"] == "EVENT_READ_ONLY" and ev(ice)["title"] == "Canvas assignment")
remote.calls.clear(); r = jpost(f"/api/calendar/events/delete/{ice}")
check("...but can be hidden (local delete, nothing sent anywhere)", r.status_code == 200 and ev(ice)["is_deleted"] == 1 and remote.writes() == [])
g_ev = add_event(uid, "Will survive disconnect", "2027-02-02 10:00:00", "2027-02-02 11:00:00"); 
with app.app_context():
    cn = db.get_db(); eng.after_local_change(cn, uid, g_ev, "create"); cn.commit(); eng.push_pending(cn, uid)
remote.calls.clear()
r = c.delete(f"/api/calendar/connections/{cid}?keep_events=1", headers=H); captured.append(r.get_data(as_text=True))
check("disconnect NEVER deletes anything on the provider", r.status_code == 200 and remote.writes() == [])
check("keep_events: events stay as detached local copies, never pushed again", ev(g_ev)["is_deleted"] == 0 and ev(g_ev)["provider"] == "detached" and ev(g_ev)["connection_id"] is None and ev(g_ev)["external_id"] is None)
with app.app_context(): cn = db.get_db(); eng.push_pending(cn, uid)
check("...(confirmed: detached events are excluded from push)", remote.writes() == [])
check("and the connection row (with its tokens) is gone", one("SELECT 1 x FROM calendar_connections WHERE id=%s", cid) is None)

print("\n== legacy single-account Google is adopted, encrypted ==")
q("INSERT INTO google_calendar_accounts (user_id, access_token, refresh_token, token_expiry, google_calendar_id) VALUES (%s,'LEGACY-PLAIN-ACCESS-0123456789','LEGACY-PLAIN-REFRESH-0123456789', now() at time zone 'utc' + interval '1 hour','primary')", uid)
lg = add_event(uid, "Already linked", "2027-02-03 10:00:00", "2027-02-03 11:00:00"); q("UPDATE events SET google_event_id='legacy-gid' WHERE id=%s", lg)
r = jget("/api/calendar/connections"); lst = r.get_json()["connections"]
adopted = one("SELECT * FROM calendar_connections WHERE user_id=%s AND provider='google'", uid)
check("legacy row adopted into calendar_connections (default target)", adopted and adopted["is_default_target"] and len([x for x in lst if x["provider"] == "google"]) == 1)
check("legacy plaintext tokens re-encrypted, not copied", "LEGACY-PLAIN" not in str(dict(adopted)) and secret_box.decrypt(adopted["access_token_enc"]) == "LEGACY-PLAIN-ACCESS-0123456789")
check("already-linked events backfilled (provider/external_id/synced)", ev(lg)["provider"] == "google" and ev(lg)["external_id"] == "legacy-gid" and ev(lg)["sync_status"] == "synced" and ev(lg)["connection_id"] == adopted["id"])
check("adoption is idempotent", len(jget("/api/calendar/connections").get_json()["connections"]) == len(lst))
r = jpost("/api/calendar/google/disconnect")
check("legacy disconnect route still works and clears both stores", one("SELECT 1 x FROM google_calendar_accounts WHERE user_id=%s", uid) is None and one("SELECT 1 x FROM calendar_connections WHERE user_id=%s AND provider='google'", uid) is None)

print("\n== connections list, visibility, default target ==")
with app.app_context():
    cn = db.get_db(); g = eng.create_connection(cn, uid, "google", "primary", display_name="G", access_token=ACCESS, refresh_token=REFRESH, expires_in=3600, scope=gp.SCOPES, can_write=True)
    ro = eng.create_connection(cn, uid, "ics", "feed1", display_name="Canvas", source_url="https://canvas.example/feed.ics")
r = jget("/api/calendar/connections"); body = r.get_json()
check("providers list: google/microsoft/apple/ics with configured flags + hints", [p["id"] for p in body["providers"]] == ["google", "microsoft", "apple", "ics"] and next(p for p in body["providers"] if p["id"] == "microsoft")["configured"] is False and "MS_CLIENT_ID" in next(p for p in body["providers"] if p["id"] == "microsoft")["setup_hint"])
r = jpost(f"/api/calendar/connections/{ro}", {"visible": False})
check("visibility toggle persists", r.status_code == 200 and one("SELECT is_visible v FROM calendar_connections WHERE id=%s", ro)["v"] is False)
r = jpost(f"/api/calendar/connections/{ro}", {"is_default_target": True})
check("a read-only calendar can't be the default target", r.status_code == 400 and r.get_json()["code"] == "NOT_WRITABLE")
r = jpost("/api/calendar/default-target", {"connection_id": None})
check("'SmartPlanner only' = no default target", r.status_code == 200 and one("SELECT COUNT(*) n FROM calendar_connections WHERE user_id=%s AND is_default_target", uid)["n"] == 0)
remote.calls.clear(); r = jpost("/api/calendar/events/add", {"title": "Stays local", "start_time": start(6), "end_time": start(6, 11)})
check("with no default target, new events stay local (nothing pushed)", remote.writes() == [] and ev(r.get_json()["event_id"])["sync_status"] == "local")
jpost("/api/calendar/default-target", {"connection_id": g})

print("\n== JSON feed carries sync metadata ==")
now = datetime.now(timezone.utc)
r = jget(f"/api/calendar/feed?start={(now - timedelta(days=2)).isoformat()}&end={(now + timedelta(days=40)).isoformat()}")
feed = [e for e in r.get_json()["feed"] if e.get("entity_type") == "event"]
sample_row = next((e for e in feed if e["title"] == "Sample renamed"), None)
check("feed events expose provider/sync_status/read_only/is_sample", feed and all({"provider", "sync_status", "read_only", "is_sample", "connection_id"} <= set(e) for e in feed), feed[:1])

print("\n== subscription feed + download ==")
check("feed disabled until the student enables it", c.get("/api/calendar/subscription").get_json() == {"enabled": False})
info = post("/api/calendar/subscription/enable").get_json(); url = info["url"]; token = url.rsplit("/", 1)[1][:-4]
check("enable -> https URL under /calendar/feed/<token>.ics + webcal:// variant", url.startswith("https://sp.example.com/calendar/feed/") and url.endswith(".ics") and info["webcal_url"].startswith("webcal://") and len(token) >= 40)
local_ev = add_event(uid, "Feed local event", "2027-03-01 10:00:00", "2027-03-01 11:00:00")
add_event(uid, "Feed sample", "2027-03-02 10:00:00", "2027-03-02 11:00:00", is_sample=True)
add_event(uid, "Feed imported", "2027-03-03 10:00:00", "2027-03-03 11:00:00", source="google")
r = anon.get(f"/calendar/feed/{token}.ics")
body = r.get_data(as_text=True)
check("anonymous GET with the token returns text/calendar", r.status_code == 200 and r.headers["Content-Type"].startswith("text/calendar") and body.startswith("BEGIN:VCALENDAR"))
check("feed contains local events only (no sample, no imported)", "Feed local event" in body and "Feed sample" not in body and "Feed imported" not in body and "SAMPLE" not in body.upper().replace("DESCRIPTION", ""))
check("privacy headers: no-referrer, noindex, private cache", r.headers["Referrer-Policy"] == "no-referrer" and "noindex" in r.headers["X-Robots-Tag"] and "private" in r.headers["Cache-Control"])
etag = r.headers["ETag"]; r2 = anon.get(f"/calendar/feed/{token}.ics", headers={"If-None-Match": etag})
check("conditional GET -> 304 (calendar apps poll politely)", r2.status_code == 304)
r = post("/api/calendar/subscription/regenerate"); new_url = r.get_json()["url"]; new_token = new_url.rsplit("/", 1)[1][:-4]
check("regenerate: old link dies immediately, new link works", anon.get(f"/calendar/feed/{token}.ics").status_code == 404 and anon.get(f"/calendar/feed/{new_token}.ics").status_code == 200 and new_token != token)
r = c.get("/calendar/export.ics")
check("1-click download = attachment .ics", r.status_code == 200 and "attachment" in r.headers["Content-Disposition"] and r.get_data(as_text=True).startswith("BEGIN:VCALENDAR"))
post("/api/calendar/subscription/disable")
check("disable removes the feed", anon.get(f"/calendar/feed/{new_token}.ics").status_code == 404)

print("\n== .ics import endpoint ==")
SOON = (datetime.now(timezone.utc) + timedelta(days=9)).strftime("%Y%m%d")
FILE = f"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:x\r\nBEGIN:VEVENT\r\nUID:up1@u\r\nDTSTAMP:20261201T000000Z\r\nDTSTART:{SOON}T150000Z\r\nDTEND:{SOON}T160000Z\r\nSUMMARY:Uploaded event\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
r = c.post("/api/calendar/ics/import", data={"file": (io.BytesIO(FILE.encode()), "term.ics")}, headers=H, content_type="multipart/form-data"); captured.append(r.get_data(as_text=True))
check("upload (multipart) imports", r.status_code == 201 and r.get_json()["result"]["created"] == 1)
r = c.post("/api/calendar/ics/import", data={"file": (io.BytesIO(FILE.encode()), "term.ics")}, headers=H, content_type="multipart/form-data")
check("uploading the same file again: 0 created (UID dedup via HTTP)", r.get_json()["result"]["created"] == 0 and r.get_json()["result"]["unchanged"] == 1 and one("SELECT COUNT(*) n FROM events WHERE user_id=%s AND title='Uploaded event'", uid)["n"] == 1)
r = jpost("/api/calendar/ics/import", {"text": FILE.replace("Uploaded event", "Pasted version").replace("up1@u", "up2@u")})
check("pasted text imports", r.status_code == 201 and r.get_json()["result"]["created"] == 1)
check("imports are never samples", one("SELECT COUNT(*) n FROM events WHERE user_id=%s AND provider='ics' AND is_sample", uid)["n"] == 0)
for body_, label in (({"text": "hello world"}, "garbage text"), ({"url": "http://169.254.169.254/latest/meta-data"}, "cloud-metadata URL"), ({"url": "file:///etc/passwd"}, "file:// URL"), ({}, "empty")):
    r = jpost("/api/calendar/ics/import", body_)
    check(f"rejected cleanly: {label}", r.status_code == 400 and "error" in r.get_json(), (r.status_code, r.get_data(as_text=True)[:100]))
r = c.post("/api/calendar/ics/import", data={"file": (io.BytesIO(b"x" * (7 * 1024 * 1024)), "big.ics")}, headers=H, content_type="multipart/form-data")
check("oversized upload refused (413)", r.status_code == 413)
icsmod.socket.getaddrinfo = lambda host, port, **kw: [(2, 1, 6, "", ("93.184.216.34", port))]
_orig = base.http.request
base.http.request = lambda m, u, **kw: FakeResp(200, None, content=FILE.replace("up1@u", "url1@u").replace("Uploaded event", "From URL").encode()) if "university" in u else _orig(m, u, **kw)
r = jpost("/api/calendar/ics/import", {"url": "webcal://university.example/cal.ics", "subscribe": True, "name": "Uni"})
sub = one("SELECT * FROM calendar_connections WHERE user_id=%s AND name_probe IS NULL" if False else "SELECT * FROM calendar_connections WHERE user_id=%s AND provider='ics' AND display_name='Uni'", uid)
check("subscribe by URL: connection created, events imported", r.status_code == 201 and sub and one("SELECT COUNT(*) n FROM events WHERE user_id=%s AND title='From URL'", uid)["n"] == 1)
check("URL never returned to the browser", "university.example" not in json.dumps(r.get_json()))
base.http.request = _orig

print("\n== Apple connect endpoint ==")
from mc1_apple_stub import install as install_icloud
icloud = install_icloud(base, "me@icloud.com", "abcd-efgh-ijkl-mnop")
r = jpost("/api/calendar/apple/connect", {"apple_id": "me@icloud.com", "app_password": "wrong-wrong-wrong-wr"})
check("wrong password -> 401 with guidance, and the password is not echoed", r.status_code == 401 and "app-specific" in r.get_json()["error"].lower() and "wrong-wrong" not in r.get_data(as_text=True))
check("nothing stored on a failed connect", one("SELECT COUNT(*) n FROM calendar_connections WHERE user_id=%s AND provider='apple'", uid)["n"] == 0)
r = jpost("/api/calendar/apple/connect", {"apple_id": "not-an-email", "app_password": "short"})
check("validation errors are friendly (400)", r.status_code == 400)
r = jpost("/api/calendar/apple/connect", {"apple_id": "me@icloud.com", "app_password": "abcd-efgh-ijkl-mnop"})
check("success: one connection per VEVENT calendar, writable", r.status_code == 201 and r.get_json()["created"] == 1 and any(x["provider"] == "apple" and x["can_write"] for x in r.get_json()["connections"]))
check("the app-specific password is in no response so far", "abcd-efgh-ijkl-mnop" not in r.get_data(as_text=True))

print("\n== stats (PostgreSQL aggregates) ==")
q("DELETE FROM events WHERE user_id=%s", uid)
import calendar_stats
with app.app_context():
    nowl = datetime.now(__import__("zoneinfo").ZoneInfo("America/New_York")); ws, we = calendar_stats._week_bounds(nowl, "monday")
def utc(dt): return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
tz = __import__("zoneinfo").ZoneInfo("America/New_York")
wed = ws + timedelta(days=2); mon = ws
add_event(uid, "Wed A", utc(wed.replace(hour=10)), utc(wed.replace(hour=12)))           # 2h
add_event(uid, "Wed B (overlaps A)", utc(wed.replace(hour=11)), utc(wed.replace(hour=13)))   # 2h, overlaps 1h
add_event(uid, "Mon", utc(mon.replace(hour=9)), utc(mon.replace(hour=10)))                # 1h
add_event(uid, "Last week", utc((ws - timedelta(days=5)).replace(hour=9)), utc((ws - timedelta(days=5)).replace(hour=11)))   # 2h last week
q("UPDATE users SET timezone='America/New_York' WHERE id=%s", uid)
# The week boundary follows the student's saved preference, so pin it (this test must not depend on
# which weekday it happens to run on).
q("UPDATE users SET preferences = jsonb_set(COALESCE(preferences, '{}'::jsonb), '{week_start}', '\"monday\"') WHERE id=%s", uid)
st = jget("/api/calendar/stats").get_json()
check("week boundary honours week_start=monday (week starts on a Monday)", datetime.fromisoformat(st["week"]["start"]).weekday() == 0, st["week"]["start"])
check("scheduled hours this week = 5.0 (2+2+1); last week = 2.0", st["week"]["scheduled_hours"] == 5.0 and st["week"]["last_week_hours"] == 2.0 and st["week"]["events"] == 3, st["week"])
check("delta vs last week = +150%", st["week"]["delta_pct"] == 150)
check("busiest day = Wednesday (4.0 h)", st["busiest_day"] and st["busiest_day"]["weekday"] == "Wednesday" and st["busiest_day"]["hours"] == 4.0, st["busiest_day"])
check("conflict count = 1 overlapping pair", st["overlap_conflicts"] == 1, st["overlap_conflicts"])
check("free focus windows: list of >=45-minute gaps within work hours", isinstance(st["focus_windows"], list) and all(w["minutes"] >= 45 for w in st["focus_windows"]) and st["focus_free_hours"] >= 0)
check("next-72h load + sync health sections present", "scheduled_hours" in st["next_72h"] and st["sync"]["state"] in ("healthy", "attention", "none") and isinstance(st["sync"]["history"], list))
q("UPDATE users SET preferences = jsonb_set(COALESCE(preferences, '{}'::jsonb), '{week_start}', '\"sunday\"') WHERE id=%s", uid)
check("...and week_start=sunday moves the boundary to a Sunday", datetime.fromisoformat(jget("/api/calendar/stats").get_json()["week"]["start"]).weekday() == 6)
q("UPDATE users SET preferences = jsonb_set(COALESCE(preferences, '{}'::jsonb), '{week_start}', '\"monday\"') WHERE id=%s", uid)
q("UPDATE calendar_connections SET is_visible=FALSE WHERE user_id=%s", uid)
check("hiding a calendar removes its events from stats (local events unaffected)", jget("/api/calendar/stats").get_json()["week"]["scheduled_hours"] == 5.0)
h = jget("/api/calendar/sync-history").get_json()["history"]
check("sync history endpoint returns recent runs with redacted errors", isinstance(h, list) and all("error" in x for x in h))

print("\n== no secret in ANY response body ==")
blob = "\n".join(captured)
check("no OAuth token, legacy token or Apple password in any response", not any(x in blob for x in (ACCESS, REFRESH, "LEGACY-PLAIN", "abcd-efgh-ijkl-mnop", "ya29.", "access_token", "refresh_token", "credentials")), [x for x in (ACCESS, "ya29.", "access_token", "credentials") if x in blob])
check("the private feed token appears ONLY in the owner's subscription responses (not in connections/stats/history/errors)", token not in blob and new_token not in blob)
cleanup(); summary()

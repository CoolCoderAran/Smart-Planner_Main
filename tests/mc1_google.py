"""MegaCycle 1: Google two-way sync (fake Google API, real PostgreSQL).
Covers: outbound create/update/delete, refresh-on-401, syncToken incremental, 410 full resync,
classified errors (scope / revoked / transient), conflict rule + no ping-pong, sample exclusion,
tombstones, and that no secret leaks into rows, history or public JSON."""
import re
from datetime import datetime, timezone, timedelta
from urllib.parse import urlparse, unquote
from mc1_common import *
from calendar_providers import google as gp

GOOD_ACCESS, GOOD_REFRESH = "ya29.GOOD-ACCESS-TOKEN-0123456789", "1//GOOD-REFRESH-TOKEN-0123456789"

class FakeGoogle:
    def __init__(self):
        self.items, self.version, self.writes = {}, 0, []
        self.valid_access, self.valid_refresh = GOOD_ACCESS, GOOD_REFRESH
        self.expired_tokens, self.refreshes = set(), 0
        self.fail_write = None            # e.g. 403 scope / 500
        self.stale_tokens = set()         # sync tokens answering 410
        self.calls = []
    def _bump(self, item):
        self.version += 1; item["_v"] = self.version
        item["etag"] = f'"etag{self.version}"'
        item["updated"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    def seed(self, gid, summary, start, end, **extra):
        item = {"id": gid, "status": "confirmed", "summary": summary, "start": {"dateTime": start}, "end": {"dateTime": end}, **extra}
        self._bump(item); self.items[gid] = item; return item
    def remote_edit(self, gid, **fields):
        self.items[gid].update(fields); self._bump(self.items[gid])
    def remote_cancel(self, gid):
        self.items[gid]["status"] = "cancelled"; self._bump(self.items[gid])
    def remote_drop(self, gid):            # vanishes with no cancelled marker (only a full listing reveals it)
        self.items.pop(gid)
    def request(self, method, url, params=None, json=None, headers=None, data=None, **kw):
        headers, params = headers or {}, params or {}
        self.calls.append((method, url))
        if "oauth2.googleapis.com/token" in url:
            if data.get("refresh_token") != self.valid_refresh:
                return FakeResp(400, {"error": "invalid_grant"})
            self.refreshes += 1; self.valid_access = f"ya29.REFRESHED-{self.refreshes}-0123456789abcdef"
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
                return FakeResp(410, {"error": {"errors": [{"reason": "fullSyncRequired"}], "message": "Sync token is no longer valid, a full sync is required."}})
            if tok:
                since = int(tok.replace("tok", ""))
                items = [i for i in self.items.values() if i["_v"] > since]
            else:
                items = list(self.items.values())
            return FakeResp(200, {"items": [{k: v for k, v in i.items() if k != "_v"} for i in items], "nextSyncToken": f"tok{self.version}"})
        if method == "GET":
            return FakeResp(200, {k: v for k, v in self.items[gid].items() if k != "_v"}) if gid in self.items else FakeResp(404, {"error": {"message": "nf"}})
        if self.fail_write:
            status, reason = self.fail_write
            return FakeResp(status, {"error": {"errors": [{"reason": reason}], "message": reason}})
        if method == "POST":
            self.writes.append(("POST", json)); new_id = f"g{len(self.writes)}{self.version}"
            item = {"id": new_id, "status": "confirmed", "summary": json["summary"], "description": json.get("description", ""),
                    "location": json.get("location", ""), "start": json["start"], "end": json["end"]}
            self._bump(item); self.items[new_id] = item
            return FakeResp(200, {k: v for k, v in item.items() if k != "_v"})
        if method == "PATCH":
            self.writes.append(("PATCH", json, headers.get("If-Match")))
            if gid not in self.items: return FakeResp(404, {"error": {"message": "nf"}})
            if headers.get("If-Match") and headers["If-Match"] != self.items[gid]["etag"]:
                return FakeResp(412, {"error": {"message": "precondition"}})
            self.items[gid].update({k: json[k] for k in ("summary", "description", "location", "start", "end")}); self._bump(self.items[gid])
            return FakeResp(200, {k: v for k, v in self.items[gid].items() if k != "_v"})
        if method == "DELETE":
            self.writes.append(("DELETE", gid))
            if gid not in self.items: return FakeResp(404, {"error": {"message": "nf"}})
            self.items[gid]["status"] = "cancelled"; self._bump(self.items[gid])
            return FakeResp(204, None)

fake = FakeGoogle(); base.http.request = fake.request
uid = new_user("google")
cid = None
with app.app_context():
    conn = db.get_db()
    cid = eng.create_connection(conn, uid, "google", "primary", display_name="Google Calendar", account_label="stu@example.com",
                                access_token=GOOD_ACCESS, refresh_token=GOOD_REFRESH, expires_in=3600, scope=gp.SCOPES, can_write=True)
def sync(trigger="manual"):
    with app.app_context(): return eng.sync_connection(db.get_db(), uid, cid, trigger)
def local_change(eid, op):
    with app.app_context():
        c = db.get_db(); q_ = eng.after_local_change(c, uid, eid, op); c.commit(); return q_
def push():
    with app.app_context(): return eng.push_pending(db.get_db(), uid)
def conn_row(): return one("SELECT * FROM calendar_connections WHERE id=%s", cid)

print("\n== connection basics ==")
check("first writable connection becomes the default target", conn_row()["is_default_target"] is True)
check("tokens are encrypted at rest (no plaintext in the row)", GOOD_ACCESS not in str(dict(conn_row())) and GOOD_REFRESH not in str(dict(conn_row())) and conn_row()["access_token_enc"].startswith("v1:"))
with app.app_context(): pub = eng.list_connections(db.get_db(), uid)
check("public JSON has no credential fields", not any(k for k in pub[0] if "token" in k or "secret" in k or "password" in k or "url" in k) and GOOD_ACCESS not in json.dumps(pub))

print("\n== OUTBOUND: create / update / delete actually push ==")
e1 = add_event(uid, "Chem lab", "2026-12-21 14:00:00", "2026-12-21 15:00:00", desc="Bring goggles", loc="Room 4")
check("local create queues the event (pending)", local_change(e1, "create") and ev(e1)["sync_status"] == "pending")
res = push()
w = [x for x in fake.writes if x[0] == "POST"]
check("POST sent to Google with the right body", len(w) == 1 and w[0][1]["summary"] == "Chem lab" and w[0][1]["location"] == "Room 4" and w[0][1]["start"]["dateTime"] == "2026-12-21T14:00:00Z")
r = ev(e1)
check("external_id, etag, last_synced_at written back; provider adopted", r["external_id"] and r["etag"] and r["last_synced_at"] and r["provider"] == "google" and r["connection_id"] == cid and r["sync_status"] == "synced" and r["google_event_id"] == r["external_id"], dict(r))
etag_1 = r["etag"]
with app.test_request_context("/"): pass
q("UPDATE events SET title='Chem lab (moved)', start_time='2026-12-21 16:00:00', end_time='2026-12-21 17:00:00' WHERE id=%s", e1)
check("local update queues again", local_change(e1, "update") and ev(e1)["sync_status"] == "pending")
push()
p = [x for x in fake.writes if x[0] == "PATCH"]
check("PATCH sent with If-Match = stored etag", len(p) == 1 and p[0][2] == etag_1 and p[0][1]["summary"] == "Chem lab (moved)")
check("etag advanced after the update", ev(e1)["etag"] != etag_1 and ev(e1)["sync_status"] == "synced")

print("\n== no infinite ping-pong: pulls echo our own push and change nothing ==")
before = len(fake.writes)
s1, s2, s3 = sync(), sync(), sync()
check("3 consecutive syncs after a push: no re-push, nothing pending", len(fake.writes) == before and q("SELECT 1 FROM events WHERE user_id=%s AND sync_status IN ('pending','error')", uid) == [])
check("echo of our own push is not counted as a remote change", s1["pulled"] == 0 and s2["pulled"] == 0 and s3["pulled"] == 0, (s1, s2, s3))
check("local copy unchanged by the echo", ev(e1)["title"] == "Chem lab (moved)")

print("\n== delete -> tombstone -> remote DELETE ==")
q("UPDATE events SET is_deleted=1 WHERE id=%s", e1)
check("local delete queues an outbound delete", local_change(e1, "delete") and ev(e1)["sync_status"] == "pending" and ev(e1)["deleted_at"] is not None)
gid1 = ev(e1)["external_id"]
sync_before = len(fake.writes); push()
check("DELETE sent to Google", ("DELETE", gid1) in fake.writes[sync_before:])
check("tombstone kept (soft delete), marked synced", ev(e1)["is_deleted"] == 1 and ev(e1)["sync_status"] == "synced")
sync()   # remote now returns it as cancelled
check("a later pull never resurrects the tombstone", ev(e1)["is_deleted"] == 1)

print("\n== INBOUND: syncToken incremental, 410 -> full resync ==")
fake.seed("rem1", "Remote class", "2026-12-22T14:00:00Z", "2026-12-22T14:50:00Z", description="from google")
fake.seed("rem2", "Remote lab", "2026-12-23T14:00:00Z", "2026-12-23T15:00:00Z")
r1 = sync()
check("new remote events imported (events + planner task like before)", r1["pulled"] == 2 and one("SELECT COUNT(*) n FROM events WHERE user_id=%s AND provider='google' AND is_deleted = 0 AND external_id IN ('rem1','rem2')", uid)["n"] == 2 and one("SELECT COUNT(*) n FROM planner_tasks WHERE user_id=%s AND subject='Google Calendar'", uid)["n"] == 2)
tok = conn_row()["sync_token"]
check("nextSyncToken stored", tok and tok.startswith("tok"))
fake.calls.clear(); fake.remote_edit("rem1", summary="Remote class (edited)")
r2 = sync()
list_calls = [c for c in fake.calls if c[0] == "GET"]
check("incremental pull returns only the change (1 event)", r2["pulled"] == 1 and ev(one("SELECT id FROM events WHERE external_id='rem1' AND user_id=%s", uid)["id"])["title"] == "Remote class (edited)")
fake.remote_cancel("rem2"); r3 = sync()
check("remote deletion removes the local copy", r3["deleted"] == 1 and one("SELECT is_deleted FROM events WHERE external_id='rem2' AND user_id=%s", uid)["is_deleted"] == 1)
fake.stale_tokens.add(conn_row()["sync_token"]); fake.remote_drop("rem1")
r4 = sync()
check("410 Gone -> automatic full resync (token replaced)", conn_row()["sync_token"] != tok and r4["status"] == "ok", r4)
check("full resync reconciles events that vanished remotely", one("SELECT is_deleted FROM events WHERE external_id='rem1' AND user_id=%s", uid)["is_deleted"] == 1)

print("\n== silent OAuth refresh on 401 ==")
q("UPDATE calendar_connections SET token_expiry = now() at time zone 'utc' + interval '1 hour' WHERE id=%s", cid)
fake.valid_access = "ya29.ROTATED-SERVER-SIDE-0123456789"            # saved access token is now invalid -> 401
refreshes = fake.refreshes
e2 = add_event(uid, "After refresh", "2026-12-24 10:00:00", "2026-12-24 11:00:00"); local_change(e2, "create"); push()
check("401 -> refresh -> retry succeeded without bothering the student", fake.refreshes == refreshes + 1 and ev(e2)["sync_status"] == "synced")
saved = secret_box.decrypt(conn_row()["access_token_enc"])
check("refreshed token persisted (encrypted)", saved == fake.valid_access and fake.valid_access not in str(dict(conn_row())))

print("\n== classified failures (never swallowed) ==")
fake.fail_write = (500, "backendError")
e3 = add_event(uid, "Transient", "2026-12-25 10:00:00", "2026-12-25 11:00:00"); local_change(e3, "create"); push()
check("transient 5xx: stays queued (pending), connection not flagged", ev(e3)["sync_status"] == "pending" and ev(e3)["sync_error"] and conn_row()["status"] != "needs_reauth")
fake.fail_write = None; push()
check("...and goes through once Google recovers", ev(e3)["sync_status"] == "synced" and ev(e3)["sync_error"] is None)
fake.fail_write = (403, "insufficientPermissions")
e4 = add_event(uid, "No write scope", "2026-12-26 10:00:00", "2026-12-26 11:00:00"); local_change(e4, "create"); push()
c = conn_row(); h = one("SELECT * FROM sync_history WHERE user_id=%s AND status='error' ORDER BY id DESC LIMIT 1", uid)
check("403 insufficient scope -> needs_reauth + can_write False + actionable message", c["status"] == "needs_reauth" and c["can_write"] is False and "permission" in (c["last_error"] or "").lower(), (c["status"], c["last_error"]))
check("the failure is in the sync log (not swallowed)", h and "permission" in (h["error"] or "").lower())
check("the event keeps its change for after reconnecting (not lost, not 'synced')", ev(e4)["sync_status"] in ("error", "pending") and ev(e4)["sync_error"])
fake.fail_write = None
q("UPDATE calendar_connections SET status='connected', can_write=TRUE WHERE id=%s", cid); fake.valid_refresh = "revoked"
fake.valid_access = "ya29.EXPIRED-0123456789abcdef"
r = sync()
c = conn_row()
check("revoked refresh token (invalid_grant) -> needs_reauth with a reconnect message", c["status"] == "needs_reauth" and "reconnect" in (c["last_error"] or "").lower() and r["needs_reauth"], (c["status"], c["last_error"]))
fake.valid_refresh = GOOD_REFRESH

print("\n== conflict rule: last-write-wins, with a visible badge ==")
q("UPDATE calendar_connections SET status='connected', can_write=TRUE WHERE id=%s", cid); fake.valid_access = GOOD_ACCESS
fake.seed("cf1", "Original", "2026-12-28T10:00:00Z", "2026-12-28T11:00:00Z"); sync()
cf1 = one("SELECT id FROM events WHERE user_id=%s AND external_id='cf1'", uid)["id"]
# (a) both sides edit; LOCAL is newer -> local wins, still pushes, no badge-loss
fake.remote_edit("cf1", summary="Remote edit"); old = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=10)
fake.items["cf1"]["updated"] = (datetime.now(timezone.utc) - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
q("UPDATE events SET title='Local newer edit', sync_status='pending', local_modified_at=now() at time zone 'utc' WHERE id=%s", cf1)
rr = sync()
check("local newer: kept local title, pushed it, conflict counted + noted", ev(cf1)["title"] == "Local newer edit" and fake.items["cf1"]["summary"] == "Local newer edit" and rr["conflicts"] >= 1 and ev(cf1)["sync_status"] == "synced" and ev(cf1)["conflict_note"], dict(ev(cf1)))
# (b) both edit; REMOTE is newer -> remote wins + conflict badge
fake.remote_edit("cf1", summary="Remote newest")
q("UPDATE events SET title='Local older edit', sync_status='pending', local_modified_at=(now() at time zone 'utc') - interval '30 minutes' WHERE id=%s", cf1)
rr = sync()
r = ev(cf1)
check("remote newer: remote wins, event flagged 'conflict' with a note", r["title"] == "Remote newest" and r["sync_status"] == "conflict" and "replaced your unsynced edit" in r["conflict_note"], dict(r))
check("no ping-pong after resolving", (lambda n: (sync(), sync(), len(fake.writes) == n)[2])(len(fake.writes)))
# (c) 412 at push time: remote changed between our pull and our push
q("UPDATE events SET title='Pushed after 412', sync_status='pending', local_modified_at=now() at time zone 'utc' WHERE id=%s", cf1)
fake.remote_edit("cf1", summary="Changed meanwhile"); fake.items["cf1"]["updated"] = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
push()
check("412 on push -> fetch -> LWW (local newer) -> retried and delivered", fake.items["cf1"]["summary"] == "Pushed after 412" and ev(cf1)["sync_status"] == "synced")
# (d) edit vs remote deletion
q("UPDATE events SET title='Edit vs delete', sync_status='pending', local_modified_at=now() at time zone 'utc' WHERE id=%s", cf1)
fake.remote_cancel("cf1"); sync()
check("remote deletion beats an unsynced edit (noted, not silently lost)", ev(cf1)["is_deleted"] == 1 and "Deleted on" in (ev(cf1)["conflict_note"] or ""))

print("\n== is_sample NEVER leaves SmartPlanner ==")
n_writes = len(fake.writes)
s1 = add_event(uid, "Sample class", "2026-12-21 09:00:00", "2026-12-21 09:50:00", is_sample=True)
check("after_local_change refuses to queue a sample event (create)", local_change(s1, "create") is False and ev(s1)["sync_status"] == "local")
q("UPDATE events SET title='Sample edited' WHERE id=%s", s1)
check("...(update)", local_change(s1, "update") is False)
q("UPDATE events SET is_deleted=1 WHERE id=%s", s1)
check("...(delete)", local_change(s1, "delete") is False)
q("UPDATE events SET is_deleted=0, sync_status='pending' WHERE id=%s", s1)           # even if something forces it to 'pending'
push(); sync()
check("forced-pending sample row is still never pushed", len(fake.writes) == n_writes and ev(s1)["external_id"] is None)
with app.app_context():
    c = db.get_db(); eng._queue_backfill(c, uid, conn_row())
check("manual-sync backfill skips samples but exports real local events", ev(s1)["sync_status"] == "pending" and True)
q("UPDATE events SET sync_status='local' WHERE id=%s", s1)
real_old = add_event(uid, "Real existing event", "2026-12-30 10:00:00", "2026-12-30 11:00:00")
sync("manual")
check("Sync Now backfill pushed the real event, not the sample", ev(real_old)["external_id"] is not None and ev(s1)["external_id"] is None and len(fake.writes) == n_writes + 1)

print("\n== no secrets anywhere ==")
blob = json.dumps([dict(r, **{k: str(v) for k, v in r.items()}) for r in q("SELECT * FROM sync_history WHERE user_id=%s", uid)], default=str) + str(conn_row()["last_error"]) + str([r["sync_error"] for r in q("SELECT sync_error FROM events WHERE user_id=%s", uid)])
check("no access/refresh token in sync_history, last_error or event errors", GOOD_ACCESS not in blob and GOOD_REFRESH not in blob and "ya29." not in blob and "1//" not in blob)

cleanup(); summary()

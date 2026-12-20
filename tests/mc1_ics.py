"""MegaCycle 1: universal .ics (no API keys): import + UID dedup, live subscription, private feed."""
from datetime import datetime, timezone, timedelta
from mc1_common import *
from calendar_providers import ics as icsmod
import icalendar

def vcal(*events):
    return "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Canvas//EN\r\n" + "".join(events) + "END:VCALENDAR\r\n"
def vevent(uid, summary, start, end, extra=""):
    return f"BEGIN:VEVENT\r\nUID:{uid}\r\nDTSTAMP:20261201T000000Z\r\nDTSTART:{start}\r\nDTEND:{end}\r\nSUMMARY:{summary}\r\n{extra}END:VEVENT\r\n"
uid = new_user("ics")
def imp(text, name="Imported .ics"):
    with app.app_context():
        c = db.get_db(); r = eng.import_ics_text(c, uid, text, name); c.commit(); return r
def rows(): return q("SELECT * FROM events WHERE user_id=%s AND provider='ics' ORDER BY start_time, id", uid)
SOON = (datetime.now(timezone.utc) + timedelta(days=5)).strftime("%Y%m%d")

print("\n== import + UID de-duplication ==")
FEED = vcal(vevent("a1@canvas", "Essay 2 due", f"{SOON}T235900Z", f"{SOON}T235900Z"),
            vevent("a2@canvas", "Quiz 4", f"{SOON}T150000Z", f"{SOON}T160000Z", "DESCRIPTION:Chapters 3\\n4\r\nLOCATION:Hall B\r\n"))
r1 = imp(FEED)
check("first import creates both events", r1["created"] == 2 and r1["total"] == 2 and len(rows()) == 2, r1)
check("imported rows are NOT samples, carry provider/source/external_id/etag", all(r["is_sample"] is False and r["provider"] == "ics" and r["source"] == "ics" and r["external_id"] and r["etag"] and r["sync_status"] == "synced" for r in rows()))
check("fields mapped (description newline, location)", any(r["description"] == "Chapters 3\n4" and r["location"] == "Hall B" for r in rows()))
r2 = imp(FEED)
check("re-importing the SAME file creates no duplicates (UID dedup)", r2["created"] == 0 and r2["unchanged"] == 2 and len(rows()) == 2, r2)
r3 = imp(vcal(vevent("a1@canvas", "Essay 2 due (extended)", f"{SOON}T235900Z", f"{SOON}T235900Z"), vevent("a2@canvas", "Quiz 4", f"{SOON}T150000Z", f"{SOON}T160000Z", "DESCRIPTION:Chapters 3\\n4\r\nLOCATION:Hall B\r\n")))
check("a changed UID updates IN PLACE (same row id)", r3["updated"] == 1 and r3["unchanged"] == 1 and len(rows()) == 2 and any(r["title"] == "Essay 2 due (extended)" for r in rows()), r3)
ids_before = sorted(r["id"] for r in rows()); imp(FEED); 
check("row ids are stable across re-imports", sorted(r["id"] for r in rows()) == ids_before)
check("a database unique index backs the dedup", one("SELECT 1 x FROM pg_indexes WHERE indexname='idx_events_connection_external'") is not None)
try:
    with db.get_pool().connection() as c:
        cid = rows()[0]["connection_id"]
        c.execute("INSERT INTO events (user_id,title,start_time,end_time,connection_id,external_id) VALUES (%s,'dup','2026-12-30 10:00:00','2026-12-30 11:00:00',%s,%s)", (uid, cid, rows()[0]["external_id"]))
    dup = False
except Exception as e:
    dup = "idx_events_connection_external" in str(e)
check("...so even a racing writer cannot create a duplicate", dup)

print("\n== recurrence, cancellations, hostile input ==")
REC = vcal(vevent("weekly@uni", "Chem lecture", f"{SOON}T140000Z", f"{SOON}T145000Z", "RRULE:FREQ=WEEKLY;COUNT=4\r\n"))
rr = imp(REC)
inst = [r for r in rows() if r["title"] == "Chem lecture"]
check("RRULE expanded into separate dedup-able instances", len(inst) == 4 and len({r["external_id"] for r in inst}) == 4, len(inst))
check("re-import of the series is idempotent", imp(REC)["created"] == 0 and len([r for r in rows() if r["title"] == "Chem lecture"]) == 4)
imp(vcal(vevent("a2@canvas", "Quiz 4", f"{SOON}T150000Z", f"{SOON}T160000Z", "STATUS:CANCELLED\r\n")))
check("STATUS:CANCELLED removes that event", one("SELECT is_deleted FROM events WHERE user_id=%s AND title='Quiz 4'", uid)["is_deleted"] == 1)
mixed = imp(vcal(vevent("ok@x", "Good one", f"{SOON}T100000Z", f"{SOON}T110000Z"), "BEGIN:VEVENT\r\nSUMMARY:no start\r\nEND:VEVENT\r\n"))
check("one malformed VEVENT doesn't sink the file", mixed["created"] == 1 and mixed["skipped"] >= 1, mixed)
for bad, label in (("not a calendar", "plain text"), ("BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nDTSTART:garbage\r\nEND:VEVENT", "truncated/garbage")):
    try: imp(bad); ok = False
    except base.ProviderError as e: ok = e.code == "invalid_ics"
    check(f"invalid input ({label}) -> clean ProviderError, nothing written", ok)
evil = imp(vcal(vevent("x@x", "Title\x00with\x07controls" + "A" * 400, f"{SOON}T100000Z", f"{SOON}T110000Z", "DESCRIPTION:" + "B" * 5000 + "\r\n")))
t = one("SELECT title, description FROM events WHERE user_id=%s AND external_id='x@x'", uid)
check("control characters stripped, title/description length-capped", "\x00" not in t["title"] and "\x07" not in t["title"] and len(t["title"]) <= 255 and len(t["description"]) <= 2000)
check("all imports are is_sample = FALSE", one("SELECT COUNT(*) n FROM events WHERE user_id=%s AND provider='ics' AND is_sample", uid)["n"] == 0)

print("\n== live subscription (fake HTTP, SSRF guard) ==")
os.environ["ICS_ALLOW_PRIVATE_HOSTS"] = "0"
served = {"body": vcal(vevent("sub1@uni", "Seminar", f"{SOON}T170000Z", f"{SOON}T180000Z"), vevent("sub2@uni", "Office hours", f"{SOON}T120000Z", f"{SOON}T130000Z")), "status": 200}
base.http.request = lambda method, url, **kw: FakeResp(served["status"], None, headers={}, content=served["body"].encode())
icsmod.socket.getaddrinfo = lambda host, port, **kw: [(2, 1, 6, "", ("93.184.216.34", port))]       # pretend DNS -> public IP
with app.app_context():
    c = db.get_db(); res = eng.subscribe_ics_url(c, uid, "webcal://university.example/feeds/abc123.ics", "University"); c.commit()
sub = one("SELECT * FROM calendar_connections WHERE user_id=%s AND provider='ics' AND external_calendar_id <> 'upload'", uid)
check("subscribe fetched + imported (webcal:// -> https)", res["status"] == "ok" and res["pulled"] == 2 and sub["status"] == "connected")
check("the subscription URL is stored encrypted and never returned", "university.example" not in str(dict(sub)) and secret_box.decrypt(sub["source_url_enc"]).startswith("https://university.example"))
with app.app_context(): pubs = json.dumps(eng.list_connections(db.get_db(), uid))
check("...nor exposed through list_connections", "abc123" not in pubs and "university.example" not in pubs)
served["body"] = vcal(vevent("sub1@uni", "Seminar (moved)", f"{SOON}T170000Z", f"{SOON}T183000Z"))
with app.app_context(): res = eng.sync_connection(db.get_db(), uid, sub["id"])
check("refresh applies updates and removes events that left the feed", res["pulled"] == 1 and res["deleted"] == 1 and one("SELECT title FROM events WHERE user_id=%s AND external_id='sub1@uni'", uid)["title"] == "Seminar (moved)" and one("SELECT is_deleted d FROM events WHERE user_id=%s AND external_id='sub2@uni'", uid)["d"] == 1, res)
served["status"] = 404
with app.app_context(): res = eng.sync_connection(db.get_db(), uid, sub["id"])
check("a 404 feed is reported (connection 'error' + message), events kept", res["status"] == "error" and one("SELECT status FROM calendar_connections WHERE id=%s", sub["id"])["status"] == "error" and one("SELECT is_deleted d FROM events WHERE user_id=%s AND external_id='sub1@uni'", uid)["d"] == 0)
served["status"], served["body"] = 200, "<html>maintenance</html>"
with app.app_context(): res = eng.sync_connection(db.get_db(), uid, sub["id"])
check("an HTML error page served as 200 is rejected without wiping events", res["status"] == "error" and one("SELECT is_deleted d FROM events WHERE user_id=%s AND external_id='sub1@uni'", uid)["d"] == 0)
for bad in ("http://127.0.0.1/a.ics", "http://169.254.169.254/latest", "https://user:pw@x.example/a.ics", "file:///etc/passwd", "https://x.example:22/a.ics"):
    try: icsmod.validate_public_url(bad); ok = False
    except base.ProviderError: ok = True
    check(f"SSRF guard blocks {bad}", ok)
icsmod.socket.getaddrinfo = lambda host, port, **kw: [(2, 1, 6, "", ("10.0.0.7", port))]
try: icsmod.validate_public_url("https://sneaky.example/a.ics"); ok = False
except base.ProviderError: ok = True
check("a public-looking hostname that RESOLVES to a private IP is blocked", ok)
big = "BEGIN:VCALENDAR\r\n" + "X-JUNK:" + "A" * (6 * 1024 * 1024)
icsmod.socket.getaddrinfo = lambda host, port, **kw: [(2, 1, 6, "", ("93.184.216.34", port))]
base.http.request = lambda m, u, **kw: FakeResp(200, None, content=big.encode())
try: icsmod.safe_fetch("https://x.example/big.ics"); ok = False
except base.ProviderError as e: ok = e.code == "too_large"
check("responses over 5 MB are refused", ok)

print("\n== private feed + export ==")
local = add_event(uid, "My own study block", "2027-01-10 15:00:00", "2027-01-10 16:00:00", desc="x, y; z", loc="Library")
ai_ev = add_event(uid, "AI planned session", "2027-01-11 15:00:00", "2027-01-11 16:00:00", source="ai")
sample = add_event(uid, "SAMPLE class", "2027-01-12 09:00:00", "2027-01-12 09:50:00", is_sample=True)
gone = add_event(uid, "Deleted one", "2027-01-13 09:00:00", "2027-01-13 09:50:00"); q("UPDATE events SET is_deleted=1 WHERE id=%s", gone)
imported = add_event(uid, "Imported from Google", "2027-01-14 09:00:00", "2027-01-14 09:50:00", source="google")
allday = add_event(uid, "Reading week", "2027-01-18", "2027-01-19", all_day=1)
with app.app_context():
    c = db.get_db(); tok1 = eng.ensure_feed_token(c, uid); tok1b = eng.ensure_feed_token(c, uid)
    feed = eng.feed_events(c, uid)
check("token is long, URL-safe, and stable until regenerated", len(tok1) >= 40 and tok1 == tok1b)
row = one("SELECT * FROM calendar_feeds WHERE user_id=%s", uid)
check("only a hash + ciphertext are stored (never the token)", tok1 not in str(dict(row)) and row["token_hash"] == secret_box.digest(tok1))
titles = {e["title"] for e in feed}
check("feed = local-origin events only", {"My own study block", "AI planned session", "Reading week"} <= titles)
check("feed EXCLUDES samples, deleted events, and imported (would duplicate)", not ({"SAMPLE class", "Deleted one", "Imported from Google", "Essay 2 due (extended)"} & titles), titles)
cal = icalendar.Calendar.from_ical(icsmod.build_ics(feed, "Syllabix"))
vs = list(cal.walk("VEVENT"))
check("valid VCALENDAR with stable UIDs", len(vs) == len(feed) and all(str(v["UID"]).startswith("sp-") and str(v["UID"]).endswith("@smartplanner") for v in vs))  # UID suffix is frozen (legacy brand); see calendar_providers/ics.py
check("all-day event emitted as DATE; timed as UTC", any(not hasattr(v["DTSTART"].dt, "hour") for v in vs) and any(str(v["SUMMARY"]) == "My own study block" and v["DTSTART"].dt.tzinfo is not None for v in vs))
check("text with commas/semicolons round-trips", any(str(v.get("DESCRIPTION")) == "x, y; z" for v in vs))
with app.app_context():
    c = db.get_db(); found = eng.user_for_feed_token(c, tok1); nope = eng.user_for_feed_token(c, tok1 + "x"); none = eng.user_for_feed_token(c, "")
check("token resolves to its owner; wrong/empty token resolves to nobody", found == uid and nope is None and none is None)
with app.app_context():
    c = db.get_db(); tok2 = eng.rotate_feed_token(c, uid); old = eng.user_for_feed_token(c, tok1); new = eng.user_for_feed_token(c, tok2)
check("regenerating kills the old URL immediately and issues a new one", tok2 != tok1 and old is None and new == uid)

cleanup(); summary()



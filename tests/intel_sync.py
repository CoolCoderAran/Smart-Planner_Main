"""Syllabix Intelligence v2 x calendar sync. Every AI change goes through the provider-agnostic
outbox (calendar_engine.after_local_change + push_pending), so synced Google, Outlook and iCloud
events are PATCHed or DELETEd remotely, never orphaned, and restores re-create or update them.
Also: free/busy (transparency) is imported from every provider and reaches the scheduler."""
from datetime import datetime, timedelta, timezone
from itertools import count
from uuid import uuid4
from zoneinfo import ZoneInfo
from intel_common import check, summary, client, q, one, app, jdump
import calendar_engine
import db
import rebalance
from calendar_providers import google, microsoft, ics
from calendar_providers.base import ProviderError, PushResult, Window

RUN = uuid4().hex[:8]
_seq = count(1)
def gid(name):
    """google_event_id has a global unique index: keep remote ids unique across runs."""
    return f"{name}-{RUN}-{next(_seq)}"

class RecordingProvider:
    supports_push = True
    def __init__(self, name): self.name, self.calls, self.fail_delete = name, [], False
    def push_create(self, conn, event):
        ext = gid(f"{self.name}-ev"); self.calls.append(("create", ext, event["start_time"]))
        return PushResult(external_id=ext, etag="e1")
    def push_update(self, conn, event):
        self.calls.append(("update", event["external_id"], event["start_time"]))
        return PushResult(external_id=event["external_id"], etag="e2")
    def push_delete(self, conn, event):
        if self.fail_delete: raise ProviderError("Service busy", retryable=True)
        self.calls.append(("delete", event["external_id"], event["start_time"]))
    def fetch(self, conn, external_id): return None
    def ops(self): return [c[0] for c in self.calls]

_real_get_provider = calendar_engine.get_provider
def connected(c, provider):
    """Give ``c``'s user a writable default-target connection whose provider records pushes."""
    fake = RecordingProvider(provider)
    calendar_engine.get_provider = lambda name: fake
    with app.app_context():
        conn = db.get_db()
        cid = calendar_engine.create_connection(conn, c.user_id, provider, f"cal-{RUN}", display_name=provider,
                                                access_token="tok", can_write=True)
        conn.commit()
    return fake, cid

def apply_blocks(c, *blocks):
    r = c.post("/api/calendar/apply-schedule", json={"blocks": list(blocks)})
    return r.get_json()["event_ids"], r.get_json()["revision_id"]

ev = lambda event_id: one("SELECT * FROM events WHERE id = %s", event_id)


for provider in ("google", "microsoft", "apple"):
    print(f"== {provider}: undo deletes the remote copy, restore re-creates it")
    c = client()
    fake, cid = connected(c, provider)
    (event_id,), rev_id = apply_blocks(c, {"title": "Study", "date": "2030-03-01", "start_time": "09:00", "end_time": "10:00"})
    first = ev(event_id)["external_id"]
    check("AI block pushed once to the default calendar", fake.ops() == ["create"] and ev(event_id)["connection_id"] == cid
          and ev(event_id)["sync_status"] == "synced")
    r = c.post(f"/api/intelligence/revisions/{rev_id}/undo", json={})
    check("undo queues the delete in the same transaction", r.status_code == 200 and r.get_json()["pending_calendar_sync"] == 1)
    check("remote copy deleted (no orphan)", ev(event_id)["is_deleted"] == 1 and fake.calls[-1][:2] == ("delete", first)
          and ev(event_id)["sync_status"] == "synced")
    r = c.post(f"/api/intelligence/revisions/{rev_id}/restore", json={})
    e = ev(event_id)
    check("restore re-creates it (not a PATCH onto a 404)", r.status_code == 200 and e["is_deleted"] == 0 and e["deleted_at"] is None
          and fake.ops() == ["create", "delete", "create"] and e["external_id"] not in (None, first) and e["sync_status"] == "synced")
    if provider == "google":
        check("google_event_id follows the new remote id", e["google_event_id"] == e["external_id"])

print("== restore before the queued delete ran becomes an update")
c = client()
fake, _cid = connected(c, "microsoft")
(event_id,), rev_id = apply_blocks(c, {"title": "Study", "date": "2030-03-02", "start_time": "09:00", "end_time": "10:00"})
remote = ev(event_id)["external_id"]
fake.fail_delete = True
c.post(f"/api/intelligence/revisions/{rev_id}/undo", json={})
check("delete stays queued while the provider is busy", ev(event_id)["is_deleted"] == 1 and ev(event_id)["sync_status"] == "pending"
      and ev(event_id)["external_id"] == remote)
fake.fail_delete = False
c.post(f"/api/intelligence/revisions/{rev_id}/restore", json={})
check("restore keeps the remote id and PATCHes it", ev(event_id)["is_deleted"] == 0 and ev(event_id)["external_id"] == remote
      and ev(event_id)["sync_status"] == "synced" and fake.ops() == ["create", "update"])

for provider in ("google", "apple"):
    print(f"== {provider}: rebalance moves and removes synced blocks remotely")
    c = client()
    fake, _cid = connected(c, provider)
    task_id = c.post("/planner/add", json={"title": "Essay", "estimated_minutes": 60}).get_json()["task"]["id"]
    ids, _rev = apply_blocks(c, {"task_id": task_id, "title": "Essay", "date": "2030-04-01", "start_time": "09:00", "end_time": "10:00"},
                             {"task_id": task_id, "title": "Essay", "date": "2030-04-02", "start_time": "09:00", "end_time": "10:00"})
    remotes = [ev(e)["external_id"] for e in ids]
    start = datetime(2030, 4, 3, 14, 0, tzinfo=timezone.utc)
    option = {"label": "Recommended", "blocks": [{"task_id": task_id, "title": "Essay", "chunk_index": 1, "chunk_count": 1,
              "start": start.isoformat(), "end": (start + timedelta(hours=1)).isoformat(),
              "start_utc": "2030-04-03 14:00:00", "end_utc": "2030-04-03 15:00:00"}]}
    with app.app_context():
        conn = db.get_db()
        result = rebalance.apply_option(conn, c.user_id, option, now=datetime(2030, 3, 31, tzinfo=timezone.utc))
        conn.commit()
    calendar_engine.schedule_push(c.user_id)
    pushed = {x[0]: x for x in fake.calls[2:]}
    check("one moved, one removed, none created; push needed",
          (result["moved"], result["removed"], result["created"], result["needs_push"]) == (1, 1, 0, True))
    check("moved block PATCHed, surplus DELETEd", set(pushed) == {"update", "delete"} and pushed["update"][1] in remotes
          and pushed["update"][2] == "2030-04-03 14:00:00" and pushed["delete"][1] in remotes and pushed["delete"][1] != pushed["update"][1])
    check("one live block left with the PATCHed remote id",
          q("SELECT external_id, start_time FROM events WHERE user_id = %s AND is_deleted = 0", c.user_id)
          == [{"external_id": pushed["update"][1], "start_time": "2030-04-03 14:00:00"}])

print("== undoing a task also DELETEs its synced study blocks remotely")
c = client()
fake, _cid = connected(c, "google")
r = c.post("/planner/accept-proposal", json={"title": "Chem lab", "estimated_minutes": 60, "due_date": "2030-05-10"})
task_id, task_rev = r.get_json()["task_id"], r.get_json()["revision_id"]
(block,), _rev = apply_blocks(c, {"task_id": task_id, "title": "Chem lab", "date": "2030-05-08", "start_time": "09:00", "end_time": "10:00"})
remote = ev(block)["external_id"]
r = c.post(f"/api/intelligence/revisions/{task_rev}/undo", json={})
check("block removed with its task and DELETEd on Google", r.get_json()["linked_blocks_removed"] == 1 and ev(block)["is_deleted"] == 1
      and fake.calls[-1][:2] == ("delete", remote), jdump(r.get_json()))
c.post(f"/api/intelligence/revisions/{task_rev}/restore", json={})
check("restore re-creates it on Google", ev(block)["is_deleted"] == 0 and fake.ops()[-1] == "create"
      and ev(block)["external_id"] not in (None, remote))

print("== local-only events are never pushed")
c = client()
fake = RecordingProvider("ics"); calendar_engine.get_provider = lambda name: fake
_ids, rev_id = apply_blocks(c, {"title": "Study", "date": "2030-05-01", "start_time": "09:00", "end_time": "10:00"})
body = c.post(f"/api/intelligence/revisions/{rev_id}/undo", json={}).get_json()
check("no connection: nothing queued, nothing pushed", body["pending_calendar_sync"] == 0 and fake.calls == [])
calendar_engine.get_provider = _real_get_provider

print("== free/busy is imported from every provider")
g_free = google._to_remote({"id": "h1", "summary": "Holiday", "start": {"date": "2030-06-03"}, "end": {"date": "2030-06-04"},
                            "transparency": "transparent", "etag": "x"})
g_busy = google._to_remote({"id": "m1", "summary": "Meeting", "start": {"dateTime": "2030-06-03T15:00:00Z"},
                            "end": {"dateTime": "2030-06-03T16:00:00Z"}, "etag": "y"})
check("Google: transparency=transparent -> free; omitted -> busy", (g_free.transparency, g_busy.transparency) == ("transparent", "opaque"))
m_free = microsoft._to_remote({"id": "o1", "subject": "Birthday", "isAllDay": True, "showAs": "free",
                               "start": {"dateTime": "2030-06-03T00:00:00"}, "end": {"dateTime": "2030-06-04T00:00:00"}})
m_tent = microsoft._to_remote({"id": "o2", "subject": "Maybe", "showAs": "tentative",
                               "start": {"dateTime": "2030-06-03T15:00:00"}, "end": {"dateTime": "2030-06-03T16:00:00"}})
check("Outlook: showAs free -> free; tentative -> busy", (m_free.transparency, m_tent.transparency) == ("transparent", "opaque"))
ICS = """BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//t//t//EN\r
BEGIN:VEVENT\r\nUID:a@t\r\nDTSTART;VALUE=DATE:20300603\r\nDTEND;VALUE=DATE:20300604\r\nSUMMARY:Spirit week\r\nTRANSP:TRANSPARENT\r\nEND:VEVENT\r
BEGIN:VEVENT\r\nUID:b@t\r\nDTSTART:20300603T150000Z\r\nDTEND:20300603T160000Z\r\nSUMMARY:Office hours\r\nX-MICROSOFT-CDO-BUSYSTATUS:FREE\r\nEND:VEVENT\r
BEGIN:VEVENT\r\nUID:c@t\r\nDTSTART:20300603T170000Z\r\nDTEND:20300603T180000Z\r\nSUMMARY:Class\r\nEND:VEVENT\r
END:VCALENDAR\r\n"""
parsed, _skipped = ics.parse_ics(ICS, timezone.utc, Window(datetime(2030, 6, 1, tzinfo=timezone.utc), datetime(2030, 6, 30, tzinfo=timezone.utc)))
by_title = {e.title: e.transparency for e in parsed}
check("ICS (and iCloud, which parses ICS): TRANSP and Outlook busy-status honoured; default busy",
      by_title == {"Spirit week": "transparent", "Office hours": "transparent", "Class": "opaque"}, by_title)

print("== the engine stores it, updates it, and backfills rows synced before it existed")
c = client("America/New_York")
with app.app_context():
    conn = db.get_db()
    cid = calendar_engine.create_connection(conn, c.user_id, "google", f"tr-{RUN}", display_name="g", access_token="t", can_write=True)
    c_row = one("SELECT * FROM calendar_connections WHERE id = %s", cid)
    now, tz = calendar_engine._now(), ZoneInfo("America/New_York")
    day = (datetime.now(timezone.utc) + timedelta(days=2)).date()
    holiday = google._to_remote({"id": gid("hol"), "summary": "School holiday", "start": {"date": day.isoformat()},
                                 "end": {"date": (day + timedelta(days=1)).isoformat()}, "transparency": "transparent", "etag": "v1"})
    calendar_engine.apply_remote(conn, c.user_id, c_row, holiday, now, tz)
    conn.commit()
    row = one("SELECT id, transparency FROM events WHERE connection_id = %s AND external_id = %s", cid, holiday.external_id)
    check("new remote event stored as free", row["transparency"] == "transparent")
    q("UPDATE events SET transparency = 'opaque' WHERE id = %s", row["id"])          # a row synced before the column
    outcome = calendar_engine.apply_remote(conn, c.user_id, c_row, holiday, now, tz)   # same etag
    conn.commit()
    check("same etag but stale free/busy -> backfilled", outcome == "updated" and ev(row["id"])["transparency"] == "transparent", outcome)
    busy = google._to_remote({**{"id": holiday.external_id, "summary": "School holiday", "start": {"date": day.isoformat()},
                                 "end": {"date": (day + timedelta(days=1)).isoformat()}, "etag": "v2"}})
    outcome = calendar_engine.apply_remote(conn, c.user_id, c_row, busy, now, tz)
    conn.commit()
    check("changed to busy on Google -> updated locally", outcome == "updated" and ev(row["id"])["transparency"] == "opaque", outcome)
    calendar_engine.apply_remote(conn, c.user_id, c_row, holiday, now, tz); conn.commit()

c.post("/planner/add", json={"title": "Essay", "estimated_minutes": 600, "due_date": (day + timedelta(days=4)).isoformat()})
plan = c.post("/api/intelligence/rebalance", json={"time_budget_ms": 250}).get_json()
cap = {m["date"]: m["capacity_minutes"] for m in plan["options"][0]["day_metrics"]}
check("a free all-day Google event leaves the day open for study", cap.get(day.isoformat(), 0) > 0, cap)

summary()

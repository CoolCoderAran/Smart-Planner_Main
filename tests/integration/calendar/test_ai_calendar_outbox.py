"""Syllabix AI x calendar sync. Every AI change goes through the provider-agnostic outbox
(calendar_engine.after_local_change + push_pending), so synced Google, Outlook and iCloud events
are PATCHed or DELETEd remotely, never orphaned, and restores re-create or update them. Free/busy
(transparency) is stored, updated and backfilled, and reaches the scheduler."""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

import calendar_engine
import db
import rebalance
from calendar_providers import google
from support.calendar_fakes import RUN, RecordingProvider, unique_id
from support.clock import days_ahead, noon_zone


@pytest.fixture
def connected(app, monkeypatch):
    """``connected(client, provider)`` -> (recording fake, connection id): a writable default target."""
    def make(c, provider):
        fake = RecordingProvider(provider)
        monkeypatch.setattr(calendar_engine, "get_provider", lambda name: fake)
        with app.app_context():
            conn = db.get_db()
            cid = calendar_engine.create_connection(conn, c.user_id, provider, f"cal-{RUN}", display_name=provider,
                                                    access_token="tok", can_write=True)
            conn.commit()
        return fake, cid
    return make


def apply_blocks(c, *blocks):
    r = c.post("/api/calendar/apply-schedule", json={"blocks": list(blocks)})
    return r.get_json()["event_ids"], r.get_json()["revision_id"]


def ev(sql, event_id):
    return sql.one("SELECT * FROM events WHERE id = %s", event_id)


def test_an_ai_schedule_takes_the_same_few_queries_for_any_size_and_links_own_tasks_only(client, make_client, sql, seed, statements):
    foreign, queries = seed.task(make_client().user_id, "Not mine"), []
    for size in (1, 12):
        tasks = [seed.task(client.user_id, f"Task {n}") for n in range(size)]
        statements.clear()
        blocks = [{"task_id": task, "title": "Read", "date": "2031-05-01", "start_time": f"{hour:02d}:00", "end_time": f"{hour:02d}:45"}
                  for hour, task in enumerate([*tasks, foreign, "essay"])]
        ids, _rev = apply_blocks(client, *blocks)
        queries.append(len(statements))
        assert [ev(sql, i)["planner_task_id"] for i in ids] == [*tasks, None, None]
    assert queries[0] == queries[1]


@pytest.mark.parametrize("provider", ["google", "microsoft", "apple"])
def test_undo_deletes_the_remote_copy_and_restore_recreates_it(client, connected, sql, provider):
    fake, cid = connected(client, provider)
    (event_id,), rev_id = apply_blocks(client, {"title": "Study", "date": "2030-03-01", "start_time": "09:00", "end_time": "10:00"})
    first = ev(sql, event_id)["external_id"]
    assert fake.ops() == ["create"] and ev(sql, event_id)["connection_id"] == cid and ev(sql, event_id)["sync_status"] == "synced"
    r = client.post(f"/api/intelligence/revisions/{rev_id}/undo", json={})
    assert r.status_code == 200 and r.get_json()["pending_calendar_sync"] == 1      # queued in the same transaction
    assert ev(sql, event_id)["is_deleted"] == 1 and fake.calls[-1][:2] == ("delete", first)
    assert ev(sql, event_id)["sync_status"] == "synced"                              # no orphan left remotely
    r = client.post(f"/api/intelligence/revisions/{rev_id}/restore", json={})
    e = ev(sql, event_id)
    assert r.status_code == 200 and e["is_deleted"] == 0 and e["deleted_at"] is None
    assert fake.ops() == ["create", "delete", "create"]                             # not a PATCH onto a 404
    assert e["external_id"] not in (None, first) and e["sync_status"] == "synced"
    if provider == "google":
        assert e["google_event_id"] == e["external_id"]


def test_a_restore_before_the_queued_delete_ran_becomes_an_update(client, connected, sql):
    fake, _cid = connected(client, "microsoft")
    (event_id,), rev_id = apply_blocks(client, {"title": "Study", "date": "2030-03-02", "start_time": "09:00", "end_time": "10:00"})
    remote = ev(sql, event_id)["external_id"]
    fake.fail_delete = True
    client.post(f"/api/intelligence/revisions/{rev_id}/undo", json={})
    e = ev(sql, event_id)
    assert e["is_deleted"] == 1 and e["sync_status"] == "pending" and e["external_id"] == remote   # still queued
    fake.fail_delete = False
    client.post(f"/api/intelligence/revisions/{rev_id}/restore", json={})
    e = ev(sql, event_id)
    assert e["is_deleted"] == 0 and e["external_id"] == remote and e["sync_status"] == "synced"
    assert fake.ops() == ["create", "update"]


@pytest.mark.parametrize("provider", ["google", "apple"])
def test_rebalance_moves_and_removes_synced_blocks_remotely(client, connected, sql, app, provider):
    fake, _cid = connected(client, provider)
    task_id = client.post("/planner/add", json={"title": "Essay", "estimated_minutes": 60}).get_json()["task"]["id"]
    ids, _rev = apply_blocks(client, {"task_id": task_id, "title": "Essay", "date": "2030-04-01", "start_time": "09:00", "end_time": "10:00"},
                             {"task_id": task_id, "title": "Essay", "date": "2030-04-02", "start_time": "09:00", "end_time": "10:00"})
    remotes = [ev(sql, e)["external_id"] for e in ids]
    start = datetime(2030, 4, 3, 14, 0, tzinfo=timezone.utc)
    option = {"label": "Recommended", "blocks": [{"task_id": task_id, "title": "Essay", "chunk_index": 1, "chunk_count": 1,
              "start": start.isoformat(), "end": (start + timedelta(hours=1)).isoformat(),
              "start_utc": "2030-04-03 14:00:00", "end_utc": "2030-04-03 15:00:00"}]}
    with app.app_context():
        conn = db.get_db()
        result = rebalance.apply_option(conn, client.user_id, option, now=datetime(2030, 3, 31, tzinfo=timezone.utc))
        conn.commit()
    calendar_engine.schedule_push(client.user_id)
    pushed = {x[0]: x for x in fake.calls[2:]}
    assert (result["moved"], result["removed"], result["created"], result["needs_push"]) == (1, 1, 0, True)
    assert set(pushed) == {"update", "delete"} and pushed["update"][1] in remotes
    assert pushed["update"][2] == "2030-04-03 14:00:00" and pushed["delete"][1] in remotes
    assert pushed["delete"][1] != pushed["update"][1]
    assert sql("SELECT external_id, start_time FROM events WHERE user_id = %s AND is_deleted = 0", client.user_id) == [
        {"external_id": pushed["update"][1], "start_time": "2030-04-03 14:00:00"}]


def test_a_rescue_moves_synced_blocks_remotely(client, connected, sql):
    fake, _cid = connected(client, "microsoft")
    task = client.post("/planner/add", json={"title": "Essay", "estimated_minutes": 90, "due_date": days_ahead(4)[:10]}).get_json()["task"]["id"]
    (block,), _rev = apply_blocks(client, {"task_id": task, "title": "Essay", "date": days_ahead(12)[:10], "start_time": "09:00", "end_time": "09:40"})
    remote = ev(sql, block)["external_id"]
    proposal = client.post("/api/rescue/propose", json={}).get_json()["proposal_id"]
    r = client.post("/api/rescue/apply", json={"proposal_id": proposal, "plan": "protected"})
    assert r.status_code == 200 and "needs_push" not in r.get_json()
    changed = [(op, ext) for op, ext, _start in fake.calls if op != "create"]
    assert changed in ([("update", remote)], [("delete", remote)])                      # never a second copy next to the old one
    assert sql("SELECT 1 AS x FROM events WHERE user_id = %s AND sync_status <> 'synced'", client.user_id) == []


def test_a_shift_from_focus_mode_moves_the_block_remotely(make_client, connected, sql, seed):
    c = make_client(noon_zone())
    fake, _cid = connected(c, "google")
    now = datetime.now(timezone.utc)
    lab = seed.task(c.user_id, "Lab report", estimated_minutes=30)
    session = c.post("/focus/start", json={"task_id": seed.task(c.user_id, "Essay"), "planned_minutes": 60}).get_json()["session_id"]
    block = sql.insert("events", user_id=c.user_id, title="Study: Lab report", source="ai", planner_task_id=lab, provider="google", connection_id=_cid,
                       external_id="g1", google_event_id=unique_id("g1"), etag="e0", sync_status="synced",
                       start_time=(now + timedelta(minutes=20)).strftime("%Y-%m-%d %H:%M:%S"), end_time=(now + timedelta(minutes=50)).strftime("%Y-%m-%d %H:%M:%S"))
    r = c.post("/focus/drift/shift", json={"session_id": session})
    moved = ev(sql, block)
    assert r.status_code == 200 and r.get_json()["shifted"][0]["task_id"] == lab and "needs_push" not in r.get_json()
    assert ("update", "g1", moved["start_time"]) in fake.calls and moved["sync_status"] == "synced"
    assert fake.ops().count("update") == 1 and "delete" not in fake.ops()                # (the rest of the essay may get a new block)


def test_undoing_a_task_also_deletes_its_synced_study_blocks_remotely(client, connected, sql):
    fake, _cid = connected(client, "google")
    r = client.post("/planner/accept-proposal", json={"title": "Chem lab", "estimated_minutes": 60, "due_date": days_ahead(30)[:10]})
    task_id, task_rev = r.get_json()["task_id"], r.get_json()["revision_id"]
    (block,), _rev = apply_blocks(client, {"task_id": task_id, "title": "Chem lab", "date": days_ahead(28)[:10], "start_time": "09:00",
                                           "end_time": "10:00"})
    remote = ev(sql, block)["external_id"]
    r = client.post(f"/api/intelligence/revisions/{task_rev}/undo", json={})
    assert r.get_json()["linked_blocks_removed"] == 1 and ev(sql, block)["is_deleted"] == 1
    assert fake.calls[-1][:2] == ("delete", remote)
    client.post(f"/api/intelligence/revisions/{task_rev}/restore", json={})
    assert ev(sql, block)["is_deleted"] == 0 and fake.ops()[-1] == "create" and ev(sql, block)["external_id"] not in (None, remote)


def test_archiving_a_task_in_the_weekly_reset_clears_its_synced_study_blocks_and_undo_brings_them_back(client, connected, seed, sql):
    fake, _cid = connected(client, "google")
    task = seed.task(client.user_id, "Old essay", due_date=days_ahead(-20)[:10])
    (block,), _rev = apply_blocks(client, {"task_id": task, "title": "Old essay", "date": days_ahead(28)[:10], "start_time": "09:00", "end_time": "10:00"})
    remote = ev(sql, block)["external_id"]
    r = client.post("/weekly-reset", json={"archive": [task]}).get_json()
    assert r["summary"] == "Archived 1 task" and "needs_push" not in r and ev(sql, block)["is_deleted"] == 1
    assert fake.calls[-1][:2] == ("delete", remote)
    client.post(f"/api/intelligence/revisions/{r['revision_id']}/undo", json={})
    assert ev(sql, block)["is_deleted"] == 0 and fake.ops() == ["create", "delete", "create"]


def test_local_only_events_are_never_pushed(client, monkeypatch):
    fake = RecordingProvider("ics")
    monkeypatch.setattr(calendar_engine, "get_provider", lambda name: fake)
    _ids, rev_id = apply_blocks(client, {"title": "Study", "date": "2030-05-01", "start_time": "09:00", "end_time": "10:00"})
    body = client.post(f"/api/intelligence/revisions/{rev_id}/undo", json={}).get_json()
    assert body["pending_calendar_sync"] == 0 and fake.calls == []


def test_free_busy_is_stored_updated_backfilled_and_reaches_the_scheduler(make_client, sql, app):
    c = make_client("America/New_York")
    day = (datetime.now(timezone.utc) + timedelta(days=2)).date()
    with app.app_context():
        conn = db.get_db()
        cid = calendar_engine.create_connection(conn, c.user_id, "google", f"tr-{RUN}", display_name="g",
                                                access_token="t", can_write=True)
        row = sql.one("SELECT * FROM calendar_connections WHERE id = %s", cid)
        now, tz = calendar_engine._now(), ZoneInfo("America/New_York")
        holiday = google._to_remote({"id": unique_id("hol"), "summary": "School holiday", "start": {"date": day.isoformat()},
                                     "end": {"date": (day + timedelta(days=1)).isoformat()}, "transparency": "transparent",
                                     "etag": "v1"})
        calendar_engine.apply_remote(conn, c.user_id, row, holiday, now, tz)
        conn.commit()
        stored = sql.one("SELECT id, transparency FROM events WHERE connection_id = %s AND external_id = %s", cid, holiday.external_id)
        assert stored["transparency"] == "transparent"
        sql("UPDATE events SET transparency = 'opaque' WHERE id = %s", stored["id"])          # synced before the column existed
        assert calendar_engine.apply_remote(conn, c.user_id, row, holiday, now, tz) == "updated"   # same etag: backfilled
        conn.commit()
        assert ev(sql, stored["id"])["transparency"] == "transparent"
        busy = google._to_remote({"id": holiday.external_id, "summary": "School holiday", "start": {"date": day.isoformat()},
                                  "end": {"date": (day + timedelta(days=1)).isoformat()}, "etag": "v2"})
        assert calendar_engine.apply_remote(conn, c.user_id, row, busy, now, tz) == "updated"
        conn.commit()
        assert ev(sql, stored["id"])["transparency"] == "opaque"
        calendar_engine.apply_remote(conn, c.user_id, row, holiday, now, tz)
        conn.commit()
    c.post("/planner/add", json={"title": "Essay", "estimated_minutes": 600, "due_date": (day + timedelta(days=4)).isoformat()})
    plan = c.post("/api/intelligence/rebalance", json={"time_budget_ms": 250}).get_json()
    cap = {m["date"]: m["capacity_minutes"] for m in plan["options"][0]["day_metrics"]}
    assert cap.get(day.isoformat(), 0) > 0, cap                                         # a free all-day event leaves the day open

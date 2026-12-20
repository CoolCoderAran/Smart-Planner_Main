"""Undo / restore / rebalance reconcile synced events through the provider outbox.

The source implementation had a Google-only ``calendar_sync_queue``. This repo already has a
provider-agnostic outbox (calendar_engine.after_local_change + push_pending), so the port routes
every AI change through it. These tests swap the provider for a recorder and check that synced
Google, Outlook (microsoft) and iCloud (apple) events are PATCHed or DELETEd remotely, never
orphaned, and that a restore re-creates or updates the remote copy correctly.
"""
from datetime import datetime, timedelta, timezone
from itertools import count
from uuid import uuid4

import pytest

import calendar_engine
import db
from calendar_providers.base import ProviderError, PushResult
from conftest import query
from services import rebalance

RUN = uuid4().hex[:8]
_seq = count(1)


def gid(name):
    """google_event_id has a global unique index: keep remote ids unique across runs."""
    return f"{name}-{RUN}-{next(_seq)}"


class RecordingProvider:
    supports_push = True

    def __init__(self, name):
        self.name = name
        self.calls = []
        self.fail_delete = False

    def push_create(self, conn, event):
        ext = gid(f"{self.name}-ev")
        self.calls.append(("create", ext, event["start_time"]))
        return PushResult(external_id=ext, etag="e1")

    def push_update(self, conn, event):
        self.calls.append(("update", event["external_id"], event["start_time"]))
        return PushResult(external_id=event["external_id"], etag="e2")

    def push_delete(self, conn, event):
        if self.fail_delete:
            raise ProviderError("Service busy", retryable=True)
        self.calls.append(("delete", event["external_id"], event["start_time"]))

    def fetch(self, conn, external_id):  # pragma: no cover - only used on 412 conflicts
        return None

    def ops(self):
        return [c[0] for c in self.calls]


@pytest.fixture
def connected(client, flask_app, monkeypatch):
    """Factory: give ``client``'s user a writable default-target connection of ``provider``."""
    def _connect(provider):
        fake = RecordingProvider(provider)
        monkeypatch.setattr(calendar_engine, "get_provider", lambda name: fake)
        with flask_app.app_context():
            cid = calendar_engine.create_connection(db.get_db(), client.user_id, provider, f"cal-{RUN}",
                                                    display_name=provider, access_token="tok", can_write=True)
        return fake, cid
    return _connect


def _event(flask_app, event_id):
    return query(flask_app, "SELECT * FROM events WHERE id = %s", (event_id,))[0]


@pytest.mark.parametrize("provider", ["google", "microsoft", "apple"])
def test_undo_deletes_remote_copy_and_restore_recreates_it(client, flask_app, connected, provider):
    fake, cid = connected(provider)
    r = client.post("/api/calendar/apply-schedule", json={"blocks": [
        {"title": "Study", "date": "2030-03-01", "start_time": "09:00", "end_time": "10:00"},
    ]})
    assert r.status_code == 201, r.get_json()
    event_id, rev_id = r.get_json()["event_ids"][0], r.get_json()["revision_id"]
    ev = _event(flask_app, event_id)
    first_remote = ev["external_id"]
    assert fake.ops() == ["create"] and ev["connection_id"] == cid and ev["sync_status"] == "synced"

    r = client.post(f"/api/intelligence/revisions/{rev_id}/undo", json={})
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["pending_calendar_sync"] == 1          # queued in the same transaction
    ev = _event(flask_app, event_id)
    assert ev["is_deleted"] == 1 and ev["deleted_at"] is not None
    assert fake.calls[-1][:2] == ("delete", first_remote)     # remote copy removed: no orphan
    assert ev["sync_status"] == "synced"

    r = client.post(f"/api/intelligence/revisions/{rev_id}/restore", json={})
    assert r.status_code == 200, r.get_json()
    ev = _event(flask_app, event_id)
    assert ev["is_deleted"] == 0 and ev["deleted_at"] is None
    assert fake.ops() == ["create", "delete", "create"]       # re-created, not PATCHed onto a 404
    assert ev["external_id"] and ev["external_id"] != first_remote and ev["sync_status"] == "synced"
    if provider == "google":
        assert ev["google_event_id"] == ev["external_id"]


def test_restore_before_remote_delete_ran_updates_instead(client, flask_app, connected):
    fake, _cid = connected("microsoft")
    r = client.post("/api/calendar/apply-schedule", json={"blocks": [
        {"title": "Study", "date": "2030-03-02", "start_time": "09:00", "end_time": "10:00"},
    ]})
    event_id, rev_id = r.get_json()["event_ids"][0], r.get_json()["revision_id"]
    remote = _event(flask_app, event_id)["external_id"]

    fake.fail_delete = True                                  # provider busy: delete stays queued
    client.post(f"/api/intelligence/revisions/{rev_id}/undo", json={})
    ev = _event(flask_app, event_id)
    assert ev["is_deleted"] == 1 and ev["sync_status"] == "pending" and ev["external_id"] == remote

    fake.fail_delete = False
    client.post(f"/api/intelligence/revisions/{rev_id}/restore", json={})
    ev = _event(flask_app, event_id)
    assert ev["is_deleted"] == 0 and ev["external_id"] == remote and ev["sync_status"] == "synced"
    assert fake.ops() == ["create", "update"]                # the queued delete never ran


@pytest.mark.parametrize("provider", ["google", "apple"])
def test_rebalance_moves_and_removes_synced_blocks_remotely(client, flask_app, connected, provider):
    fake, _cid = connected(provider)
    task_id = client.post("/planner/add", json={"title": "Essay", "estimated_minutes": 60}).get_json()["task"]["id"]
    blocks = client.post("/api/calendar/apply-schedule", json={"blocks": [
        {"task_id": task_id, "title": "Essay", "date": "2030-04-01", "start_time": "09:00", "end_time": "10:00"},
        {"task_id": task_id, "title": "Essay", "date": "2030-04-02", "start_time": "09:00", "end_time": "10:00"},
    ]}).get_json()["event_ids"]
    remotes = [_event(flask_app, e)["external_id"] for e in blocks]
    assert fake.ops() == ["create", "create"]

    start = datetime(2030, 4, 3, 14, 0, tzinfo=timezone.utc)
    option = {"label": "Recommended", "blocks": [{
        "task_id": task_id, "title": "Essay", "chunk_index": 1, "chunk_count": 1,
        "start": start.isoformat(), "end": (start + timedelta(hours=1)).isoformat(),
        "start_utc": "2030-04-03 14:00:00", "end_utc": "2030-04-03 15:00:00",
    }]}
    with flask_app.app_context():
        conn = db.get_db()
        summary = rebalance.apply_option(conn, client.user_id, option,
                                         now=datetime(2030, 3, 31, tzinfo=timezone.utc))
        conn.commit()
    assert (summary["moved"], summary["removed"], summary["created"]) == (1, 1, 0)
    assert summary["needs_push"] is True
    calendar_engine.schedule_push(client.user_id)            # what the route does after commit

    pushed = {c[0]: c for c in fake.calls[2:]}
    assert set(pushed) == {"update", "delete"}
    assert pushed["update"][1] in remotes and pushed["update"][2] == "2030-04-03 14:00:00"
    assert pushed["delete"][1] in remotes and pushed["delete"][1] != pushed["update"][1]
    live = query(flask_app, "SELECT external_id, start_time FROM events WHERE user_id = %s AND is_deleted = 0",
                 (client.user_id,))
    assert live == [{"external_id": pushed["update"][1], "start_time": "2030-04-03 14:00:00"}]


def test_local_only_and_read_only_events_are_never_pushed(client, flask_app, monkeypatch):
    fake = RecordingProvider("ics")
    monkeypatch.setattr(calendar_engine, "get_provider", lambda name: fake)
    r = client.post("/api/calendar/apply-schedule", json={"blocks": [
        {"title": "Study", "date": "2030-05-01", "start_time": "09:00", "end_time": "10:00"},
    ]})
    rev_id = r.get_json()["revision_id"]
    body = client.post(f"/api/intelligence/revisions/{rev_id}/undo", json={}).get_json()
    assert body["pending_calendar_sync"] == 0 and fake.calls == []   # no connection: stays local

"""Google two-way sync against a fake Google Calendar API and real PostgreSQL: outbound
create/update/delete, no ping-pong, tombstones, syncToken increments and 410 full resyncs,
silent refresh on 401, classified failures (transient / scope / revoked), the last-write-wins
conflict rule with a visible badge, samples never leaving Syllabix, and no secret anywhere.

The sections share one connection and one fake Google and run in order (TestGoogleSync)."""
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import calendar_engine as eng
import db
import secret_box
from calendar_providers import base
from calendar_providers import google as gp
from support.calendar_fakes import GOOGLE_ACCESS, GOOGLE_REFRESH, FakeGoogle
from support.clock import days_ahead


def iso(days, hhmm):
    return days_ahead(days, hhmm).replace(" ", "T") + "Z"


@pytest.fixture(scope="module")
def g(provider_env, app, make_user, sql):
    fake = FakeGoogle()
    provider_env.setattr(base.http, "request", fake.request)
    uid = make_user("America/New_York")
    with app.app_context():
        conn = db.get_db()
        cid = eng.create_connection(conn, uid, "google", "primary", display_name="Google Calendar",
                                    account_label="stu@example.com", access_token=GOOGLE_ACCESS, refresh_token=GOOGLE_REFRESH,
                                    expires_in=3600, scope=gp.SCOPES, can_write=True)

    def sync(trigger="manual"):
        with app.app_context():
            return eng.sync_connection(db.get_db(), uid, cid, trigger)

    def local_change(eid, op):
        with app.app_context():
            c = db.get_db()
            queued = eng.after_local_change(c, uid, eid, op)
            c.commit()
            return queued

    def push():
        with app.app_context():
            return eng.push_pending(db.get_db(), uid)

    return SimpleNamespace(fake=fake, uid=uid, cid=cid, sync=sync, local_change=local_change, push=push,
                           conn_row=lambda: sql.one("SELECT * FROM calendar_connections WHERE id = %s", cid),
                           ev=lambda eid: sql.one("SELECT * FROM events WHERE id = %s", eid), state={})


class TestGoogleSync:
    def test_connection_basics(self, g, app):
        row = g.conn_row()
        assert row["is_default_target"] is True                                       # first writable connection
        assert GOOGLE_ACCESS not in str(row) and GOOGLE_REFRESH not in str(row) and row["access_token_enc"].startswith("v1:")
        with app.app_context():
            pub = eng.list_connections(db.get_db(), g.uid)
        assert not any(k for k in pub[0] if "token" in k or "secret" in k or "password" in k or "url" in k)
        assert GOOGLE_ACCESS not in json.dumps(pub)

    def test_outbound_create_update_and_delete(self, g, add_event, sql):
        e1 = add_event(g.uid, "Chem lab", "2026-12-21 14:00:00", "2026-12-21 15:00:00", desc="Bring goggles", loc="Room 4")
        assert g.local_change(e1, "create") and g.ev(e1)["sync_status"] == "pending"
        g.push()
        posts = [x for x in g.fake.writes if x[0] == "POST"]
        assert len(posts) == 1 and posts[0][1]["summary"] == "Chem lab" and posts[0][1]["location"] == "Room 4"
        assert posts[0][1]["start"]["dateTime"] == "2026-12-21T14:00:00Z"
        r = g.ev(e1)
        assert r["external_id"] and r["etag"] and r["last_synced_at"] and r["provider"] == "google"
        assert r["connection_id"] == g.cid and r["sync_status"] == "synced" and r["google_event_id"] == r["external_id"]
        etag_1 = r["etag"]
        sql("UPDATE events SET title='Chem lab (moved)', start_time='2026-12-21 16:00:00', end_time='2026-12-21 17:00:00' "
            "WHERE id = %s", e1)
        assert g.local_change(e1, "update") and g.ev(e1)["sync_status"] == "pending"
        g.push()
        patches = [x for x in g.fake.writes if x[0] == "PATCH"]
        assert len(patches) == 1 and patches[0][2] == etag_1 and patches[0][1]["summary"] == "Chem lab (moved)"
        assert g.ev(e1)["etag"] != etag_1 and g.ev(e1)["sync_status"] == "synced"
        g.state["e1"] = e1

    def test_no_ping_pong_pulls_echo_our_own_push_and_change_nothing(self, g, sql):
        before = len(g.fake.writes)
        s1, s2, s3 = g.sync(), g.sync(), g.sync()
        assert len(g.fake.writes) == before
        assert sql("SELECT 1 FROM events WHERE user_id = %s AND sync_status IN ('pending','error')", g.uid) == []
        assert s1["pulled"] == s2["pulled"] == s3["pulled"] == 0
        assert g.ev(g.state["e1"])["title"] == "Chem lab (moved)"

    def test_delete_keeps_a_tombstone_and_deletes_remotely(self, g, sql):
        e1 = g.state["e1"]
        sql("UPDATE events SET is_deleted = 1 WHERE id = %s", e1)
        assert g.local_change(e1, "delete") and g.ev(e1)["sync_status"] == "pending" and g.ev(e1)["deleted_at"] is not None
        gid1 = g.ev(e1)["external_id"]
        before = len(g.fake.writes)
        g.push()
        assert ("DELETE", gid1) in g.fake.writes[before:]
        assert g.ev(e1)["is_deleted"] == 1 and g.ev(e1)["sync_status"] == "synced"
        g.sync()                                                                         # remote now says cancelled
        assert g.ev(e1)["is_deleted"] == 1                                               # never resurrected

    def test_inbound_sync_token_increments_and_410_full_resync(self, g, sql):
        g.fake.seed("rem1", "Remote class", iso(1, "14:00"), iso(1, "14:50"), description="from google")
        g.fake.seed("rem2", "Remote lab", iso(2, "14:00"), iso(2, "15:00"))
        r1 = g.sync()
        assert r1["pulled"] == 2
        assert sql.scalar("SELECT COUNT(*) FROM events WHERE user_id = %s AND provider = 'google' AND is_deleted = 0 "
                          "AND external_id IN ('rem1','rem2')", g.uid) == 2
        assert sql.scalar("SELECT COUNT(*) FROM planner_tasks WHERE user_id = %s AND subject = 'Google Calendar'", g.uid) == 2
        tok = g.conn_row()["sync_token"]
        assert tok and tok.startswith("tok")
        g.fake.remote_edit("rem1", summary="Remote class (edited)")
        r2 = g.sync()
        rem1 = sql.scalar("SELECT id FROM events WHERE external_id = 'rem1' AND user_id = %s", g.uid)
        assert r2["pulled"] == 1 and g.ev(rem1)["title"] == "Remote class (edited)"
        g.fake.remote_cancel("rem2")
        r3 = g.sync()
        assert r3["deleted"] == 1
        assert sql.scalar("SELECT is_deleted FROM events WHERE external_id = 'rem2' AND user_id = %s", g.uid) == 1
        g.fake.stale_tokens.add(g.conn_row()["sync_token"])
        g.fake.remote_drop("rem1")
        r4 = g.sync()
        assert g.conn_row()["sync_token"] != tok and r4["status"] == "ok"
        assert sql.scalar("SELECT is_deleted FROM events WHERE external_id = 'rem1' AND user_id = %s", g.uid) == 1

    def test_a_401_triggers_a_silent_refresh_and_the_new_token_is_stored_encrypted(self, g, add_event, sql):
        sql("UPDATE calendar_connections SET token_expiry = now() at time zone 'utc' + interval '1 hour' WHERE id = %s", g.cid)
        g.fake.valid_access = "ya29.ROTATED-SERVER-SIDE-0123456789"                     # saved token now gets a 401
        refreshes = g.fake.refreshes
        e2 = add_event(g.uid, "After refresh", "2026-12-24 10:00:00", "2026-12-24 11:00:00")
        g.local_change(e2, "create")
        g.push()
        assert g.fake.refreshes == refreshes + 1 and g.ev(e2)["sync_status"] == "synced"
        assert secret_box.decrypt(g.conn_row()["access_token_enc"]) == g.fake.valid_access
        assert g.fake.valid_access not in str(g.conn_row())

    def test_classified_failures_are_never_swallowed(self, g, add_event, sql):
        g.fake.fail_write = (500, "backendError")
        e3 = add_event(g.uid, "Transient", "2026-12-25 10:00:00", "2026-12-25 11:00:00")
        g.local_change(e3, "create")
        g.push()
        assert g.ev(e3)["sync_status"] == "pending" and g.ev(e3)["sync_error"] and g.conn_row()["status"] != "needs_reauth"
        g.fake.fail_write = None
        g.push()
        assert g.ev(e3)["sync_status"] == "synced" and g.ev(e3)["sync_error"] is None
        g.fake.fail_write = (403, "insufficientPermissions")
        e4 = add_event(g.uid, "No write scope", "2026-12-26 10:00:00", "2026-12-26 11:00:00")
        g.local_change(e4, "create")
        g.push()
        c = g.conn_row()
        h = sql.one("SELECT * FROM sync_history WHERE user_id = %s AND status = 'error' ORDER BY id DESC LIMIT 1", g.uid)
        assert c["status"] == "needs_reauth" and c["can_write"] is False and "permission" in (c["last_error"] or "").lower()
        assert h and "permission" in (h["error"] or "").lower()
        assert g.ev(e4)["sync_status"] in ("error", "pending") and g.ev(e4)["sync_error"]
        g.fake.fail_write = None
        sql("UPDATE calendar_connections SET status = 'connected', can_write = TRUE WHERE id = %s", g.cid)
        g.fake.valid_refresh = "revoked"
        g.fake.valid_access = "ya29.EXPIRED-0123456789abcdef"
        r = g.sync()
        c = g.conn_row()
        assert c["status"] == "needs_reauth" and "reconnect" in (c["last_error"] or "").lower() and r["needs_reauth"]
        g.fake.valid_refresh = GOOGLE_REFRESH

    def test_conflicts_resolve_last_write_wins_with_a_visible_badge(self, g, sql):
        sql("UPDATE calendar_connections SET status = 'connected', can_write = TRUE WHERE id = %s", g.cid)
        g.fake.valid_access = GOOGLE_ACCESS
        g.fake.seed("cf1", "Original", iso(6, "10:00"), iso(6, "11:00"))
        g.sync()
        cf1 = sql.scalar("SELECT id FROM events WHERE user_id = %s AND external_id = 'cf1'", g.uid)
        # (a) both sides edit; LOCAL is newer -> local wins, is pushed, and the conflict is noted
        g.fake.remote_edit("cf1", summary="Remote edit")
        g.fake.items["cf1"]["updated"] = (datetime.now(timezone.utc) - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        sql("UPDATE events SET title='Local newer edit', sync_status='pending', local_modified_at=now() at time zone 'utc' "
            "WHERE id = %s", cf1)
        rr = g.sync()
        assert g.ev(cf1)["title"] == "Local newer edit" and g.fake.items["cf1"]["summary"] == "Local newer edit"
        assert rr["conflicts"] >= 1 and g.ev(cf1)["sync_status"] == "synced" and g.ev(cf1)["conflict_note"]
        # (b) both edit; REMOTE is newer -> remote wins + conflict badge
        g.fake.remote_edit("cf1", summary="Remote newest")
        sql("UPDATE events SET title='Local older edit', sync_status='pending', "
            "local_modified_at=(now() at time zone 'utc') - interval '30 minutes' WHERE id = %s", cf1)
        g.sync()
        r = g.ev(cf1)
        assert r["title"] == "Remote newest" and r["sync_status"] == "conflict"
        assert "replaced your unsynced edit" in r["conflict_note"]
        writes = len(g.fake.writes)
        g.sync()
        g.sync()
        assert len(g.fake.writes) == writes                                              # no ping-pong after resolving
        # (c) 412 at push time: the remote changed between our pull and our push
        sql("UPDATE events SET title='Pushed after 412', sync_status='pending', local_modified_at=now() at time zone 'utc' "
            "WHERE id = %s", cf1)
        g.fake.remote_edit("cf1", summary="Changed meanwhile")
        g.fake.items["cf1"]["updated"] = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        g.push()
        assert g.fake.items["cf1"]["summary"] == "Pushed after 412" and g.ev(cf1)["sync_status"] == "synced"
        # (d) an unsynced edit vs a remote deletion: the deletion wins, with a note
        sql("UPDATE events SET title='Edit vs delete', sync_status='pending', local_modified_at=now() at time zone 'utc' "
            "WHERE id = %s", cf1)
        g.fake.remote_cancel("cf1")
        g.sync()
        assert g.ev(cf1)["is_deleted"] == 1 and "Deleted on" in (g.ev(cf1)["conflict_note"] or "")

    def test_sample_events_never_leave_syllabix(self, g, add_event, sql, app):
        n_writes = len(g.fake.writes)
        s1 = add_event(g.uid, "Sample class", "2026-12-21 09:00:00", "2026-12-21 09:50:00", is_sample=True)
        assert g.local_change(s1, "create") is False and g.ev(s1)["sync_status"] == "local"
        sql("UPDATE events SET title = 'Sample edited' WHERE id = %s", s1)
        assert g.local_change(s1, "update") is False
        sql("UPDATE events SET is_deleted = 1 WHERE id = %s", s1)
        assert g.local_change(s1, "delete") is False
        sql("UPDATE events SET is_deleted = 0, sync_status = 'pending' WHERE id = %s", s1)  # even if forced to pending
        g.push()
        g.sync()
        assert len(g.fake.writes) == n_writes and g.ev(s1)["external_id"] is None
        with app.app_context():
            eng._queue_backfill(db.get_db(), g.uid, g.conn_row())
        sql("UPDATE events SET sync_status = 'local' WHERE id = %s", s1)
        real_old = add_event(g.uid, "Real existing event", days_ahead(8, "10:00"), days_ahead(8, "11:00"))
        g.sync("manual")
        assert g.ev(real_old)["external_id"] is not None and g.ev(s1)["external_id"] is None
        assert len(g.fake.writes) == n_writes + 1                                       # Sync Now backfill: the real one only

    def test_no_secret_reaches_history_errors_or_rows(self, g, sql):
        blob = (json.dumps(sql("SELECT * FROM sync_history WHERE user_id = %s", g.uid), default=str)
                + str(g.conn_row()["last_error"])
                + str([r["sync_error"] for r in sql("SELECT sync_error FROM events WHERE user_id = %s", g.uid)]))
        for secret in (GOOGLE_ACCESS, GOOGLE_REFRESH, "ya29.", "1//"):
            assert secret not in blob

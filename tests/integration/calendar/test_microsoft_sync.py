"""Outlook (Microsoft Graph) sync against a fake Graph and real PostgreSQL: outbound
POST/PATCH/DELETE with If-Match and all-day bounds, no ping-pong, delta increments, @removed,
410 full resync, silent refresh with rotated refresh tokens, throttling and permission errors."""
from types import SimpleNamespace

import pytest

import calendar_engine as eng
import db
import secret_box
from calendar_providers import base
from calendar_providers import microsoft as ms
from support.calendar_fakes import FakeGraph


@pytest.fixture(scope="module")
def o(provider_env, app, make_user, sql):
    provider_env.setenv("MS_CLIENT_ID", "msid")
    provider_env.setenv("MS_CLIENT_SECRET", "mssecret")
    fake = FakeGraph()
    provider_env.setattr(base.http, "request", fake.request)
    uid = make_user("America/New_York")
    with app.app_context():
        cid = eng.create_connection(db.get_db(), uid, "microsoft", "primary", display_name="Outlook",
                                    account_label="s@school.edu", access_token=fake.access, refresh_token=fake.refresh,
                                    expires_in=3600, scope=ms.SCOPES, can_write=True)

    def sync():
        with app.app_context():
            return eng.sync_connection(db.get_db(), uid, cid, "manual")

    def change(eid, op):
        with app.app_context():
            c = db.get_db()
            r = eng.after_local_change(c, uid, eid, op)
            c.commit()
            return r

    def push():
        with app.app_context():
            return eng.push_pending(db.get_db(), uid)

    return SimpleNamespace(fake=fake, uid=uid, cid=cid, sync=sync, change=change, push=push,
                           ev=lambda eid: sql.one("SELECT * FROM events WHERE id = %s", eid),
                           token=lambda: sql.scalar("SELECT sync_token FROM calendar_connections WHERE id = %s", cid))


class TestOutlookSync:
    def test_outbound_create_update_all_day_and_delete(self, o, add_event, sql):
        e1 = add_event(o.uid, "Advising", "2027-01-05 15:00:00", "2027-01-05 15:30:00", desc="bring transcript", loc="Admin 2")
        o.change(e1, "create")
        o.push()
        post = [x for x in o.fake.writes if x[0] == "POST"][0][1]
        assert post["subject"] == "Advising" and post["location"]["displayName"] == "Admin 2"
        assert post["start"] == {"dateTime": "2027-01-05T15:00:00", "timeZone": "UTC"} and post["isAllDay"] is False
        r = o.ev(e1)
        assert r["provider"] == "microsoft" and r["external_id"] and r["etag"].startswith('W/"') and r["sync_status"] == "synced"
        sql("UPDATE events SET title = 'Advising (moved)' WHERE id = %s", e1)
        o.change(e1, "update")
        o.push()
        assert o.fake.writes[-1][0] == "PATCH" and o.fake.writes[-1][2] and o.fake.writes[-1][1]["subject"] == "Advising (moved)"
        ad = add_event(o.uid, "Reading week", "2027-01-18", "2027-01-19", all_day=1)
        o.change(ad, "create")
        o.push()
        last_post = [x for x in o.fake.writes if x[0] == "POST"][-1][1]
        assert last_post["isAllDay"] is True and last_post["end"]["dateTime"] == "2027-01-19T00:00:00"   # end exclusive
        n = len(o.fake.writes)
        o.sync()
        o.sync()
        assert len(o.fake.writes) == n and sql("SELECT 1 FROM events WHERE user_id = %s AND sync_status = 'pending'", o.uid) == []
        sql("UPDATE events SET is_deleted = 1 WHERE id = %s", e1)
        o.change(e1, "delete")
        o.push()
        assert o.fake.writes[-1][0] == "DELETE" and o.ev(e1)["is_deleted"] == 1 and o.ev(e1)["sync_status"] == "synced"

    def test_inbound_delta_removed_and_expired_delta_resync(self, o, sql):
        o.fake.seed("R1", "From Outlook", "2027-01-06T14:00:00.0000000", "2027-01-06T15:00:00.0000000", body="hi")
        r1 = o.sync()
        imp = sql.one("SELECT * FROM events WHERE user_id = %s AND external_id = 'R1'", o.uid)
        assert r1["pulled"] >= 1 and imp["start_time"] == "2027-01-06 14:00:00"          # 7-digit fractional seconds parsed
        assert o.token() and "deltatoken" in o.token()
        assert sql.scalar("SELECT COUNT(*) FROM planner_tasks WHERE user_id = %s", o.uid) == 0   # Graph makes no tasks
        o.fake.items["R1"]["subject"] = "From Outlook (edited)"
        o.fake._bump(o.fake.items["R1"])
        r2 = o.sync()
        assert r2["pulled"] == 1
        assert sql.scalar("SELECT title FROM events WHERE user_id = %s AND external_id = 'R1'", o.uid) == "From Outlook (edited)"
        o.fake.remove("R1")
        r3 = o.sync()
        assert r3["deleted"] == 1
        assert sql.scalar("SELECT is_deleted FROM events WHERE user_id = %s AND external_id = 'R1'", o.uid) == 1
        o.fake.stale_delta.add(f"d{o.fake.version}")
        o.fake.seed("R2", "After resync", "2027-01-07T10:00:00.0000000", "2027-01-07T11:00:00.0000000")
        before = o.token()
        r4 = o.sync()
        assert r4["status"] == "ok" and o.token() != before
        assert sql.scalar("SELECT COUNT(*) FROM events WHERE user_id = %s AND external_id = 'R2'", o.uid) == 1

    def test_refresh_rotation_throttling_and_permission_errors(self, o, add_event, sql):
        o.fake.access = "EwB-ROTATED-SERVERSIDE-0123456789"
        refreshes = o.fake.refreshes
        e2 = add_event(o.uid, "After 401", "2027-01-08 10:00:00", "2027-01-08 11:00:00")
        o.change(e2, "create")
        o.push()
        assert o.fake.refreshes == refreshes + 1 and o.ev(e2)["sync_status"] == "synced"
        stored = sql.scalar("SELECT refresh_token_enc FROM calendar_connections WHERE id = %s", o.cid)
        assert secret_box.decrypt(stored) == "M.R3-ROTATED-0123456789ab"                  # rotation persisted
        o.fake.fail = (429, {"error": {"code": "TooManyRequests"}})
        e3 = add_event(o.uid, "Throttled", "2027-01-09 10:00:00", "2027-01-09 11:00:00")
        o.change(e3, "create")
        o.push()
        assert o.ev(e3)["sync_status"] == "pending"
        assert sql.scalar("SELECT status FROM calendar_connections WHERE id = %s", o.cid) != "needs_reauth"
        o.fake.fail = (403, {"error": {"code": "ErrorAccessDenied"}})
        o.push()
        c = sql.one("SELECT status, can_write, last_error FROM calendar_connections WHERE id = %s", o.cid)
        assert c["status"] == "needs_reauth" and c["can_write"] is False and "permission" in c["last_error"].lower()
        assert "EwB" not in str(c["last_error"]) and "M.R3" not in str(c["last_error"])

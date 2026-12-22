"""iCloud over CalDAV against a fake CalDAV server and real PostgreSQL: discovery validates the
app-specific password, credentials are encrypted and never returned, pulls (recurring series
read-only, etag echoes, edits, removals), conditional PUT/DELETE with property preservation and
412 resolution, retries, revoked passwords, the redirect guard, and no password in any log."""
import io
import json
import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import urlparse

import icalendar
import pytest

import calendar_engine as eng
import db
import secret_box
from calendar_providers import apple as ap
from calendar_providers import base
from support.calendar_fakes import FakeICloud
from support.clock import days_ahead

APPLE_ID, APP_PW = "student@icloud.com", "abcd-efgh-ijkl-mnop"


@pytest.fixture(scope="module")
def logs():
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    root = logging.getLogger()
    old_level = root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    yield stream
    root.removeHandler(handler)
    root.setLevel(old_level)


@pytest.fixture(scope="module")
def i(provider_env, app, make_user, sql, logs):
    provider_env.setenv("APPLE_CALDAV_ALLOW_HOSTS", "")
    fake = FakeICloud(APPLE_ID, APP_PW)
    provider_env.setattr(base.http, "request", fake.request)
    cals = ap.discover(APPLE_ID, APP_PW)
    uid = make_user("America/New_York")
    with app.app_context():
        cid = eng.create_connection(db.get_db(), uid, "apple", cals[0][0], display_name="Home", account_label=APPLE_ID,
                                    credentials={"username": APPLE_ID, "password": APP_PW}, can_write=True)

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

    return SimpleNamespace(fake=fake, cals=cals, uid=uid, cid=cid, sync=sync, change=change, push=push, state={},
                           ev=lambda eid: sql.one("SELECT * FROM events WHERE id = %s", eid),
                           row=lambda: sql.one("SELECT * FROM calendar_connections WHERE id = %s", cid))


class TestICloud:
    def test_discovery_finds_event_calendars_and_validates_the_password(self, i):
        assert [n for _, n in i.cals] == ["Home"] and i.cals[0][0].endswith("/123/calendars/home/")
        with pytest.raises(base.ProviderError) as info:
            ap.discover(APPLE_ID, "wrong")
        assert info.value.code == "auth" and info.value.needs_reauth and "app-specific password" in info.value.message

    def test_credentials_are_encrypted_and_never_returned(self, i, app):
        row = i.row()
        assert APP_PW not in str(row) and APPLE_ID not in str(row.get("credentials_enc"))
        assert row["credentials_enc"].startswith("v1:")
        assert json.loads(secret_box.decrypt(row["credentials_enc"]))["password"] == APP_PW
        with app.app_context():
            pub = json.dumps(eng.list_connections(db.get_db(), i.uid))
        assert APP_PW not in pub and "credentials" not in pub

    def test_pull_expands_series_read_only_and_follows_etags(self, i, sql):
        soon = (datetime.now(timezone.utc) + timedelta(days=4)).strftime("%Y%m%d")
        h1 = i.fake.add("rem-1@icloud", "iCloud dentist", f"{soon}T150000Z", f"{soon}T160000Z")
        i.state["h2"] = i.fake.add("rem-2@icloud", "Weekly class", f"{soon}T130000Z", f"{soon}T135000Z",
                                   "RRULE:FREQ=WEEKLY;COUNT=3\r\n")
        r = i.sync()
        assert r["status"] == "ok" and r["pulled"] == 4
        single = sql.one("SELECT * FROM events WHERE user_id = %s AND title = 'iCloud dentist'", i.uid)
        assert single["external_id"].endswith("rem-1@icloud.ics") and single["etag"] == i.fake.res[h1][1]
        assert single["provider"] == "apple" and single["is_sample"] is False
        assert len(sql("SELECT 1 FROM events WHERE user_id = %s AND title = 'Weekly class' AND external_id LIKE '%%#%%'", i.uid)) == 3
        assert i.sync()["pulled"] == 0                                                    # unchanged etags
        i.fake.res[h1][0] = i.fake.res[h1][0].replace("iCloud dentist", "iCloud dentist (moved)")
        i.fake.touch(h1)
        assert i.sync()["pulled"] == 1
        assert sql.scalar("SELECT title FROM events WHERE id = %s", single["id"]) == "iCloud dentist (moved)"
        del i.fake.res[h1]
        r = i.sync()
        assert r["deleted"] == 1 and sql.scalar("SELECT is_deleted FROM events WHERE id = %s", single["id"]) == 1

    def test_push_uses_conditional_put_and_delete_and_preserves_foreign_properties(self, i, add_event, sql):
        e1 = add_event(i.uid, "Study session", days_ahead(14, "15:00"), days_ahead(14, "16:00"), desc="Calc", loc="Lib")
        i.change(e1, "create")
        i.push()
        r = i.ev(e1)
        assert r["provider"] == "apple" and r["external_id"].startswith("https://") and r["external_id"].endswith(".ics")
        assert r["etag"] and r["sync_status"] == "synced"
        path = urlparse(r["external_id"]).path
        vev = icalendar.Calendar.from_ical(i.fake.res[path][0]).walk("VEVENT")[0]
        assert str(vev["SUMMARY"]) == "Study session" and str(vev["LOCATION"]) == "Lib" and str(vev["DESCRIPTION"]) == "Calc"
        i.fake.res[path][0] = i.fake.res[path][0].replace("END:VEVENT", "X-CUSTOM-PROP:keep-me\r\nEND:VEVENT")
        sql("UPDATE events SET title = 'Study session (long)', end_time = %s WHERE id = %s", days_ahead(14, "17:00"), e1)
        i.change(e1, "update")
        i.push()
        v2 = icalendar.Calendar.from_ical(i.fake.res[path][0]).walk("VEVENT")[0]
        assert str(v2["SUMMARY"]) == "Study session (long)" and str(v2.get("X-CUSTOM-PROP")) == "keep-me" and int(v2["SEQUENCE"]) >= 1
        i.fake.touch(path)                                                                 # edited on their iPhone meanwhile
        sql("UPDATE events SET title = 'My newer edit', sync_status = 'pending', local_modified_at = now() at time zone 'utc' "
            "WHERE id = %s", e1)
        i.push()
        assert i.ev(e1)["sync_status"] in ("synced", "conflict") and "My newer edit" in i.fake.res[path][0]
        n_before = len(i.fake.res)
        sql("UPDATE events SET is_deleted = 1 WHERE id = %s", e1)
        i.change(e1, "delete")
        i.push()
        assert len(i.fake.res) == n_before - 1 and i.ev(e1)["is_deleted"] == 1 and i.ev(e1)["sync_status"] == "synced"

    def test_edits_to_a_recurring_instance_stay_local(self, i, sql):
        inst = sql.scalar("SELECT id FROM events WHERE user_id = %s AND title = 'Weekly class' ORDER BY id LIMIT 1", i.uid)
        sql("UPDATE events SET title = 'My renamed class' WHERE id = %s", inst)
        i.change(inst, "update")
        i.push()
        assert i.ev(inst)["sync_status"] == "local"
        assert "Weekly class" in i.fake.res[i.state["h2"]][0] and "My renamed" not in i.fake.res[i.state["h2"]][0]

    def test_retries_revoked_passwords_redirects_and_secrecy(self, i, add_event, sql, provider_env, logs):
        i.fake.fail_put = (503, None)
        e2 = add_event(i.uid, "Retry me", "2027-01-06 10:00:00", "2027-01-06 11:00:00")
        i.change(e2, "create")
        i.push()
        assert i.ev(e2)["sync_status"] == "pending" and i.row()["status"] != "needs_reauth"
        i.fake.fail_put = None
        i.push()
        assert i.ev(e2)["sync_status"] == "synced"
        sql("UPDATE calendar_connections SET credentials_enc = %s WHERE id = %s",
            secret_box.encrypt(json.dumps({"username": APPLE_ID, "password": "wrong"})), i.cid)
        i.sync()
        assert i.row()["status"] == "needs_reauth" and "app-specific" in i.row()["last_error"].lower()

        class Evil(FakeICloud):
            def request(self, method, url, **kw):
                if method == "PROPFIND":
                    from support.fakes import FakeResp
                    return FakeResp(302, None, headers={"Location": "https://evil.example/steal"})
                return super().request(method, url, **kw)
        provider_env.setenv("APPLE_CALDAV_BASE_URL", "")
        provider_env.setattr(base.http, "request", Evil(APPLE_ID, APP_PW).request)
        with pytest.raises(base.ProviderError) as info:
            ap.discover(APPLE_ID, APP_PW)
        assert info.value.code == "bad_host"                                              # credentials never forwarded
        history = json.dumps(sql("SELECT error FROM sync_history WHERE user_id = %s", i.uid), default=str)
        assert APP_PW not in logs.getvalue() and APP_PW not in history and APP_PW not in str(i.row()["last_error"])

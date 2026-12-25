"""Calendar HTTP routes end to end (Flask client, real PostgreSQL, a cooperative fake Google):
auth and CSRF on every write endpoint, Google OAuth scope recording, the three outbound
triggers, samples / read-only imports / disconnect safety, legacy single-account adoption,
visibility and default target, the JSON feed, the private subscription feed (+ 304s and
rotation), .ics import (upload, paste, URL, rejects), Apple connect, PostgreSQL stats, and that
no token, password or feed token appears in ANY response body.

The sections share one student and run in order (TestCalendarRoutes)."""
import io
import json
import random
import re
from datetime import datetime, timedelta, timezone
from itertools import combinations
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import pytest

import calendar_engine as eng
import calendar_stats
import db
import secret_box
from calendar_providers import base
from calendar_providers import google as gp
from calendar_providers import ics as icsmod
from support.calendar_fakes import CooperativeGoogle, FakeICloud
from support.clock import days_ahead
from support.fakes import FakeResp
from timezones import utc_text

ACCESS, REFRESH = CooperativeGoogle.ACCESS, CooperativeGoogle.REFRESH
H = {"X-CSRF-Token": "T"}


@pytest.fixture(scope="module")
def w(provider_env, app, make_user, sql):
    provider_env.delenv("MS_CLIENT_ID", raising=False)
    provider_env.delenv("MS_CLIENT_SECRET", raising=False)
    remote = CooperativeGoogle()
    provider_env.setattr(base.http, "request", remote.request)
    uid = make_user("America/New_York")
    c = app.test_client()
    with c.session_transaction() as s:
        s.update(user_id=uid, username="mc1_routes", sv=0, csrf_token="T")
    captured = []

    def post(path, body=None, **kw):
        return c.post(path, json=body if body is not None else {}, headers=H, **kw)

    def jget(path, **kw):
        r = c.get(path, **kw)
        captured.append(r.get_data(as_text=True))
        return r

    def jpost(path, body=None, **kw):
        r = post(path, body, **kw)
        captured.append(r.get_data(as_text=True))
        return r

    def start(days, hour=10):
        return (datetime.now() + timedelta(days=days)).strftime(f"%Y-%m-%dT{hour:02d}:00")

    return SimpleNamespace(remote=remote, uid=uid, c=c, anon=app.test_client(), post=post, jget=jget, jpost=jpost,
                           start=start, captured=captured, state={}, mp=provider_env,
                           ev=lambda eid: sql.one("SELECT * FROM events WHERE id = %s", eid))


def conn_row(sql, uid):
    return sql.one("SELECT * FROM calendar_connections WHERE user_id = %s AND provider = 'google'", uid)


class TestCalendarRoutes:
    def test_auth_is_required(self, w):
        assert w.anon.get("/api/calendar/connections").status_code == 401
        assert w.anon.get("/calendar/export.ics").status_code in (302, 401)
        assert w.anon.get("/calendar/feed/not-a-real-token.ics").status_code == 404

    @pytest.mark.parametrize("method, url", [
        ("POST", "/api/calendar/sync"), ("POST", "/api/calendar/default-target"), ("POST", "/api/calendar/apple/connect"),
        ("POST", "/api/calendar/ics/import"), ("POST", "/api/calendar/subscription/enable"),
        ("POST", "/api/calendar/subscription/regenerate"), ("POST", "/api/calendar/events/add"), ("POST", "/api/calendar/events/restore/1"),
        ("DELETE", "/api/calendar/connections/1"), ("PATCH", "/api/calendar/connections/1")])
    def test_every_write_endpoint_refuses_a_request_without_the_csrf_token(self, w, method, url):
        assert w.c.open(url, method=method, json={}).status_code == 403

    def test_google_oauth_records_the_granted_scope(self, w, sql):
        r = w.c.get("/api/calendar/google/connect")
        qs = parse_qs(urlparse(r.headers["Location"]).query)
        assert r.status_code == 302 and qs["access_type"] == ["offline"] and qs["prompt"] == ["consent"]
        assert "calendar.events" in qs["scope"][0] and qs["state"]
        w.remote.token_scope = gp.SCOPE_READ                                               # the student unticked "edit"
        r = w.c.get(f"/api/calendar/google/callback?code=abc&state={qs['state'][0]}")
        row = conn_row(sql, w.uid)
        assert r.status_code == 302 and "gcal_readonly=1" in r.headers["Location"]
        assert row["can_write"] is False and "calendar.events" not in row["granted_scope"]
        assert ACCESS not in str(row) and row["access_token_enc"].startswith("v1:")
        assert w.c.get("/api/calendar/google/callback?code=abc&state=WRONG").status_code == 400
        r = w.c.get("/api/calendar/google/connect")
        state = parse_qs(urlparse(r.headers["Location"]).query)["state"][0]
        w.remote.token_scope = gp.SCOPES
        r = w.c.get(f"/api/calendar/google/callback?code=abc&state={state}")
        row = conn_row(sql, w.uid)
        assert row["can_write"] is True and row["is_default_target"] and row["account_label"] == "stu@example.com"
        assert "gcal_readonly" not in r.headers["Location"]
        w.state["cid"] = row["id"]

    def test_the_three_outbound_triggers(self, w):
        w.remote.calls.clear()
        r = w.jpost("/api/calendar/events/add", {"title": "Route event", "start_time": w.start(3), "end_time": w.start(3, 11),
                                                 "location": "Hall"})
        eid = r.get_json()["event_id"]
        writes = w.remote.writes()
        assert r.status_code == 201 and len(writes) == 1 and writes[0][0] == "POST" and writes[0][2]["summary"] == "Route event"
        row = w.ev(eid)
        assert row["external_id"] and row["etag"] and row["last_synced_at"] and row["sync_status"] == "synced"
        assert row["provider"] == "google"
        w.remote.calls.clear()
        r = w.jpost(f"/api/calendar/events/update/{eid}", {"title": "Route event (edited)", "start_time": w.start(3),
                                                           "end_time": w.start(3, 12)})
        writes = w.remote.writes()
        assert r.status_code == 200 and len(writes) == 1 and writes[0][0] == "PATCH" and writes[0][2]["summary"] == "Route event (edited)"
        w.remote.calls.clear()
        r = w.jpost(f"/api/calendar/events/delete/{eid}")
        writes = w.remote.writes()
        assert r.status_code == 200 and len(writes) == 1 and writes[0][0] == "DELETE"
        assert w.ev(eid)["is_deleted"] == 1 and w.ev(eid)["deleted_at"]
        r = w.jpost("/api/calendar/events/add", {"title": "Create then fail", "start_time": w.start(4), "end_time": w.start(4, 11)})
        assert set(r.get_json()) == {"message", "event_id"}                                 # nothing provider-related echoed

    def test_samples_read_only_imports_and_disconnect_safety(self, w, add_event, sql, app):
        w.remote.calls.clear()
        today = datetime.now(timezone.utc)
        sid = add_event(w.uid, "Sample class", today.strftime("%Y-%m-%d 14:00:00"), today.strftime("%Y-%m-%d 14:50:00"),
                        is_sample=True)
        r = w.jpost(f"/api/calendar/events/update/{sid}", {"title": "Sample renamed", "start_time": w.start(0, 15),
                                                           "end_time": w.start(0, 16)})
        assert r.status_code == 200 and w.ev(sid)["title"] == "Sample renamed" and w.remote.writes() == []
        assert w.ev(sid)["sync_status"] == "local"
        assert w.jpost(f"/api/calendar/events/delete/{sid}").status_code == 200 and w.remote.writes() == []
        with app.app_context():
            cn = db.get_db()
            icid = eng.create_connection(cn, w.uid, "ics", "upload", display_name="Imported .ics")
            cn.commit()
        ice = sql.one("""INSERT INTO events (user_id,title,start_time,end_time,connection_id,external_id,provider,source,sync_status)
                         VALUES (%s,'Canvas assignment','2027-02-01 10:00:00','2027-02-01 11:00:00',%s,'u1','ics','ics','synced')
                         RETURNING id""", w.uid, icid)["id"]
        r = w.jpost(f"/api/calendar/events/update/{ice}", {"title": "hack", "start_time": w.start(5), "end_time": w.start(5, 11)})
        assert r.status_code == 403 and r.get_json()["code"] == "EVENT_READ_ONLY" and w.ev(ice)["title"] == "Canvas assignment"
        w.remote.calls.clear()
        r = w.jpost(f"/api/calendar/events/delete/{ice}")
        assert r.status_code == 200 and w.ev(ice)["is_deleted"] == 1 and w.remote.writes() == []   # hidden locally only
        g_ev = add_event(w.uid, "Will survive disconnect", "2027-02-02 10:00:00", "2027-02-02 11:00:00")
        with app.app_context():
            cn = db.get_db()
            eng.after_local_change(cn, w.uid, g_ev, "create")
            cn.commit()
            eng.push_pending(cn, w.uid)
        w.remote.calls.clear()
        r = w.c.delete(f"/api/calendar/connections/{w.state['cid']}?keep_events=1", headers=H)
        w.captured.append(r.get_data(as_text=True))
        assert r.status_code == 200 and w.remote.writes() == []                            # never deletes on the provider
        e = w.ev(g_ev)
        assert e["is_deleted"] == 0 and e["provider"] == "detached" and e["connection_id"] is None and e["external_id"] is None
        with app.app_context():
            eng.push_pending(db.get_db(), w.uid)
        assert w.remote.writes() == []
        assert sql.one("SELECT 1 AS x FROM calendar_connections WHERE id = %s", w.state["cid"]) is None

    def test_a_legacy_single_account_google_link_is_adopted_and_re_encrypted(self, w, add_event, sql):
        sql("INSERT INTO google_calendar_accounts (user_id, access_token, refresh_token, token_expiry, google_calendar_id) "
            "VALUES (%s,'LEGACY-PLAIN-ACCESS-0123456789','LEGACY-PLAIN-REFRESH-0123456789', "
            "now() at time zone 'utc' + interval '1 hour','primary')", w.uid)
        lg = add_event(w.uid, "Already linked", "2027-02-03 10:00:00", "2027-02-03 11:00:00")
        sql("UPDATE events SET google_event_id = 'legacy-gid' WHERE id = %s", lg)
        lst = w.jget("/api/calendar/connections").get_json()["connections"]
        adopted = conn_row(sql, w.uid)
        assert adopted and adopted["is_default_target"] and len([x for x in lst if x["provider"] == "google"]) == 1
        assert "LEGACY-PLAIN" not in str(adopted)
        assert secret_box.decrypt(adopted["access_token_enc"]) == "LEGACY-PLAIN-ACCESS-0123456789"
        e = w.ev(lg)
        assert e["provider"] == "google" and e["external_id"] == "legacy-gid" and e["sync_status"] == "synced"
        assert e["connection_id"] == adopted["id"]
        assert len(w.jget("/api/calendar/connections").get_json()["connections"]) == len(lst)   # idempotent
        w.jpost("/api/calendar/google/disconnect")
        assert sql.one("SELECT 1 AS x FROM google_calendar_accounts WHERE user_id = %s", w.uid) is None
        assert conn_row(sql, w.uid) is None

    def test_connections_list_visibility_and_default_target(self, w, sql, app):
        with app.app_context():
            cn = db.get_db()
            g = eng.create_connection(cn, w.uid, "google", "primary", display_name="G", access_token=ACCESS,
                                      refresh_token=REFRESH, expires_in=3600, scope=gp.SCOPES, can_write=True)
            ro = eng.create_connection(cn, w.uid, "ics", "feed1", display_name="Canvas", source_url="https://canvas.example/feed.ics")
        body = w.jget("/api/calendar/connections").get_json()
        assert [p["id"] for p in body["providers"]] == ["google", "microsoft", "apple", "ics"]
        ms = next(p for p in body["providers"] if p["id"] == "microsoft")
        assert ms["configured"] is False and ms["setup_hint"] == "Not available here yet."
        r = w.jpost(f"/api/calendar/connections/{ro}", {"visible": False})
        assert r.status_code == 200 and sql.scalar("SELECT is_visible FROM calendar_connections WHERE id = %s", ro) is False
        r = w.jpost(f"/api/calendar/connections/{ro}", {"is_default_target": True})
        assert r.status_code == 400 and r.get_json()["code"] == "NOT_WRITABLE"
        r = w.jpost("/api/calendar/default-target", {"connection_id": None})
        assert r.status_code == 200
        assert sql.scalar("SELECT COUNT(*) FROM calendar_connections WHERE user_id = %s AND is_default_target", w.uid) == 0
        w.remote.calls.clear()
        r = w.jpost("/api/calendar/events/add", {"title": "Stays local", "start_time": w.start(6), "end_time": w.start(6, 11)})
        assert w.remote.writes() == [] and w.ev(r.get_json()["event_id"])["sync_status"] == "local"
        w.jpost("/api/calendar/default-target", {"connection_id": g})

    def test_the_json_feed_carries_sync_metadata(self, w):
        now = datetime.now(timezone.utc)
        r = w.jget(f"/api/calendar/feed?start={(now - timedelta(days=2)).isoformat()}&end={(now + timedelta(days=40)).isoformat()}")
        feed = [e for e in r.get_json()["feed"] if e.get("entity_type") == "event"]
        assert feed and all({"provider", "sync_status", "read_only", "is_sample", "connection_id"} <= set(e) for e in feed)

    def test_the_private_subscription_feed(self, w, add_event):
        assert w.c.get("/api/calendar/subscription").get_json() == {"enabled": False}
        info = w.post("/api/calendar/subscription/enable").get_json()
        url = info["url"]
        token = url.rsplit("/", 1)[1][:-4]
        assert url.startswith("https://sp.example.com/calendar/feed/") and url.endswith(".ics")
        assert info["webcal_url"].startswith("webcal://") and len(token) >= 40
        add_event(w.uid, "Feed local event", days_ahead(60, "10:00"), days_ahead(60, "11:00"))
        add_event(w.uid, "Feed sample", days_ahead(61, "10:00"), days_ahead(61, "11:00"), is_sample=True)
        add_event(w.uid, "Feed imported", days_ahead(62, "10:00"), days_ahead(62, "11:00"), source="google")
        r = w.anon.get(f"/calendar/feed/{token}.ics")
        body = r.get_data(as_text=True)
        assert r.status_code == 200 and r.headers["Content-Type"].startswith("text/calendar") and body.startswith("BEGIN:VCALENDAR")
        assert "Feed local event" in body and "Feed sample" not in body and "Feed imported" not in body
        assert "SAMPLE" not in body.upper().replace("DESCRIPTION", "")
        assert r.headers["Referrer-Policy"] == "no-referrer" and "noindex" in r.headers["X-Robots-Tag"]
        assert "private" in r.headers["Cache-Control"]
        assert w.anon.get(f"/calendar/feed/{token}.ics", headers={"If-None-Match": r.headers["ETag"]}).status_code == 304
        new_url = w.post("/api/calendar/subscription/regenerate").get_json()["url"]
        new_token = new_url.rsplit("/", 1)[1][:-4]
        assert w.anon.get(f"/calendar/feed/{token}.ics").status_code == 404 and new_token != token
        assert w.anon.get(f"/calendar/feed/{new_token}.ics").status_code == 200
        r = w.c.get("/calendar/export.ics")
        assert r.status_code == 200 and "attachment" in r.headers["Content-Disposition"]
        assert r.get_data(as_text=True).startswith("BEGIN:VCALENDAR")
        w.post("/api/calendar/subscription/disable")
        assert w.anon.get(f"/calendar/feed/{new_token}.ics").status_code == 404
        w.state["tokens"] = (token, new_token)

    def test_ics_import_endpoint(self, w, sql, monkeypatch):
        soon = (datetime.now(timezone.utc) + timedelta(days=9)).strftime("%Y%m%d")
        file = (f"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:x\r\nBEGIN:VEVENT\r\nUID:up1@u\r\nDTSTAMP:20261201T000000Z\r\n"
                f"DTSTART:{soon}T150000Z\r\nDTEND:{soon}T160000Z\r\nSUMMARY:Uploaded event\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n")
        r = w.c.post("/api/calendar/ics/import", data={"file": (io.BytesIO(file.encode()), "term.ics")}, headers=H,
                     content_type="multipart/form-data")
        w.captured.append(r.get_data(as_text=True))
        assert r.status_code == 201 and r.get_json()["result"]["created"] == 1
        term = next(c for c in r.get_json()["connections"] if c["name"] == "term")                   # (the file doesn't say, so it is called like the file)
        assert term["is_file"] and term["status"] == "connected"
        r = w.jpost(f"/api/calendar/connections/{term['id']}/sync", {})
        assert (r.status_code, r.get_json()["code"]) == (400, "NO_LINK")
        r = w.c.post("/api/calendar/ics/import", data={"file": (io.BytesIO(file.encode()), "term.ics")}, headers=H,
                     content_type="multipart/form-data")
        assert r.get_json()["result"]["created"] == 0 and r.get_json()["result"]["unchanged"] == 1
        assert sql.scalar("SELECT COUNT(*) FROM events WHERE user_id = %s AND title = 'Uploaded event'", w.uid) == 1
        r = w.jpost("/api/calendar/ics/import", {"text": file.replace("Uploaded event", "Pasted version").replace("up1@u", "up2@u")})
        assert r.status_code == 201 and r.get_json()["result"]["created"] == 1
        assert sql.scalar("SELECT COUNT(*) FROM events WHERE user_id = %s AND provider = 'ics' AND is_sample", w.uid) == 0
        for body, label in (({"text": "hello world"}, "garbage"), ({"url": "http://169.254.169.254/latest/meta-data"}, "metadata"),
                            ({"url": "file:///etc/passwd"}, "file"), ({}, "empty")):
            r = w.jpost("/api/calendar/ics/import", body)
            assert r.status_code == 400 and "error" in r.get_json(), label
        r = w.c.post("/api/calendar/ics/import", data={"file": (io.BytesIO(b"x" * (7 * 1024 * 1024)), "big.ics")}, headers=H,
                     content_type="multipart/form-data")
        assert r.status_code == 413
        monkeypatch.setattr(icsmod.socket, "getaddrinfo", lambda host, port, **kw: [(2, 1, 6, "", ("93.184.216.34", port))])
        original = base.http.request
        monkeypatch.setattr(base.http, "request", lambda m, u, **kw: FakeResp(200, None, content=file.replace("up1@u", "url1@u")
                            .replace("Uploaded event", "From URL").encode()) if "university" in u else original(m, u, **kw))
        r = w.jpost("/api/calendar/ics/import", {"url": "webcal://university.example/cal.ics", "subscribe": True, "name": "Uni"})
        sub = sql.one("SELECT * FROM calendar_connections WHERE user_id = %s AND provider = 'ics' AND display_name = 'Uni'", w.uid)
        assert r.status_code == 201 and sub
        assert sql.scalar("SELECT COUNT(*) FROM events WHERE user_id = %s AND title = 'From URL'", w.uid) == 1
        assert "university.example" not in json.dumps(r.get_json())

    def test_apple_connect(self, w, sql, monkeypatch):
        icloud = FakeICloud("me@icloud.com", "abcd-efgh-ijkl-mnop")
        monkeypatch.setattr(base.http, "request", icloud.request)
        r = w.jpost("/api/calendar/apple/connect", {"apple_id": "me@icloud.com", "app_password": "wrong-wrong-wrong-wr"})
        assert r.status_code == 401 and "app-specific" in r.get_json()["error"].lower() and "wrong-wrong" not in r.get_data(as_text=True)
        assert sql.scalar("SELECT COUNT(*) FROM calendar_connections WHERE user_id = %s AND provider = 'apple'", w.uid) == 0
        assert w.jpost("/api/calendar/apple/connect", {"apple_id": "not-an-email", "app_password": "short"}).status_code == 400
        r = w.jpost("/api/calendar/apple/connect", {"apple_id": "me@icloud.com", "app_password": "abcd-efgh-ijkl-mnop"})
        assert r.status_code == 201 and r.get_json()["created"] == 1
        assert any(x["provider"] == "apple" and x["can_write"] for x in r.get_json()["connections"])
        assert "abcd-efgh-ijkl-mnop" not in r.get_data(as_text=True)

    def test_stats_are_postgres_aggregates_in_the_students_week(self, w, add_event, sql):
        sql("DELETE FROM events WHERE user_id = %s", w.uid)
        tz = ZoneInfo("America/New_York")
        ws, _we = calendar_stats._week_bounds(datetime.now(tz), "monday")

        def utc(dt):
            return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        wed = ws + timedelta(days=2)
        add_event(w.uid, "Wed A", utc(wed.replace(hour=10)), utc(wed.replace(hour=12)))
        add_event(w.uid, "Wed B (overlaps A)", utc(wed.replace(hour=11)), utc(wed.replace(hour=13)))
        add_event(w.uid, "Mon", utc(ws.replace(hour=9)), utc(ws.replace(hour=10)))
        add_event(w.uid, "Last week", utc((ws - timedelta(days=5)).replace(hour=9)), utc((ws - timedelta(days=5)).replace(hour=11)))
        sql("UPDATE users SET preferences = jsonb_set(COALESCE(preferences, '{}'::jsonb), '{week_start}', '\"monday\"') "
            "WHERE id = %s", w.uid)
        st = w.jget("/api/calendar/stats").get_json()
        assert datetime.fromisoformat(st["week"]["start"]).weekday() == 0
        assert st["week"]["scheduled_hours"] == 5.0 and st["week"]["last_week_hours"] == 2.0 and st["week"]["events"] == 3
        assert st["week"]["delta_pct"] == 150
        assert st["busiest_day"] and st["busiest_day"]["weekday"] == "Wednesday" and st["busiest_day"]["hours"] == 4.0
        assert st["overlap_conflicts"] == 1
        assert isinstance(st["focus_windows"], list) and all(x["minutes"] >= 45 for x in st["focus_windows"])
        assert st["focus_free_hours"] >= 0 and "scheduled_hours" in st["next_72h"]
        assert st["sync"]["state"] in ("healthy", "attention", "none") and isinstance(st["sync"]["history"], list)
        sql("UPDATE users SET preferences = jsonb_set(COALESCE(preferences, '{}'::jsonb), '{week_start}', '\"sunday\"') "
            "WHERE id = %s", w.uid)
        assert datetime.fromisoformat(w.jget("/api/calendar/stats").get_json()["week"]["start"]).weekday() == 6
        sql("UPDATE users SET preferences = jsonb_set(COALESCE(preferences, '{}'::jsonb), '{week_start}', '\"monday\"') "
            "WHERE id = %s", w.uid)
        sql("UPDATE calendar_connections SET is_visible = FALSE WHERE user_id = %s", w.uid)
        assert w.jget("/api/calendar/stats").get_json()["week"]["scheduled_hours"] == 5.0      # local events unaffected
        history = w.jget("/api/calendar/sync-history").get_json()["history"]
        assert isinstance(history, list) and all("error" in x for x in history)

    def test_no_secret_in_any_response_body(self, w):
        blob = "\n".join(w.captured)
        leaked = [x for x in (ACCESS, REFRESH, "LEGACY-PLAIN", "abcd-efgh-ijkl-mnop", "ya29.", "access_token",
                              "refresh_token", "credentials") if x in blob]
        assert not leaked, leaked
        token, new_token = w.state["tokens"]
        assert token not in blob and new_token not in blob                                 # only in the owner's subscription replies
        assert not re.search(r"v1:gAAAA", blob)                                            # no ciphertext either


def test_overlaps_of_the_week_match_a_check_of_every_pair(app, make_user, sql):
    """Counted by sorting: the pairwise join took 21 seconds for 5,000 overlapping events."""
    rng, week = random.Random(3), datetime(2030, 6, 3, tzinfo=timezone.utc)
    after, half_hour, total = week + timedelta(days=7), timedelta(minutes=30), 0
    for _ in range(40):
        user_id, events = make_user(), []
        for _ in range(rng.randrange(14)):
            start = week + half_hour * rng.randrange(-96, 7 * 48 + 96)
            events.append((start, start + half_hour * rng.choice((0, 0, 1, 2, 3, 6, 60, 400))))
            sql.insert("events", user_id=user_id, title="x", start_time=utc_text(start), end_time=utc_text(events[-1][1]),
                       is_all_day=0)
        expected = sum(1 for (a, b), (c, d) in combinations(events, 2)
                       if a < d and c < b and (week <= a < after or week <= c < after))
        with app.app_context():
            assert calendar_stats._overlaps(db.get_db(), user_id, week, after) == expected, events
        total += expected
    assert total > 50


def test_an_event_over_midnight_counts_on_both_sides(app, make_user, sql):
    """Regression: a trip of 51 hours made "Busiest: Monday with 51 h", and one that began last week didn't count in this one."""
    uid, monday = make_user("America/New_York"), datetime(2030, 6, 3, 12, tzinfo=ZoneInfo("America/New_York"))
    sql("UPDATE users SET preferences = '{\"week_start\": \"monday\"}' WHERE id = %s", uid)

    def event(title, *moments, **columns):
        start, end = (utc_text(datetime(2030, 6, *moment, tzinfo=ZoneInfo("America/New_York"))) for moment in moments)
        sql.insert("events", user_id=uid, title=title, start_time=start, end_time=end, is_all_day=0, **columns)
    event("Weekend away", (1, 12), (3, 6))                      # 36 h last week, 6 h this week
    event("Camp", (4, 17), (6, 20))                             # Tuesday 7 h, Wednesday 24 h, Thursday 20 h
    with app.app_context():
        stats = calendar_stats.compute(db.get_db(), uid, monday)
    assert (stats["week"]["scheduled_hours"], stats["week"]["last_week_hours"], stats["week"]["events"], stats["week"]["last_week_events"]) == (57.0, 36.0, 2, 1)
    assert (stats["busiest_day"]["weekday"], stats["busiest_day"]["hours"]) == ("Wednesday", 24.0)


def test_free_windows_are_in_order_and_inside_the_day(app, make_user, sql):
    """Regressions: they were sorted by the text of the time (10 AM before 8 AM), and an event after the working hours made one of
    them reach until 11:59 PM."""
    uid, monday = make_user("America/New_York"), datetime(2030, 6, 3, 7, tzinfo=ZoneInfo("America/New_York"))
    for title, start, end, transparency in (("Class", (3, 9), (3, 10), "opaque"), ("Essay due", (3, 23, 59), (3, 23, 59), "opaque"), ("Night train", (3, 23), (4, 7), "opaque"),
                                            ("Office hours", (4, 12), (4, 14), "transparent"), ("Lab", (4, 13), (4, 14), "opaque")):
        first, last = (utc_text(datetime(2030, 6, *moment, tzinfo=ZoneInfo("America/New_York"))) for moment in (start, end))
        sql.insert("events", user_id=uid, title=title, start_time=first, end_time=last, is_all_day=0, transparency=transparency)
    with app.app_context():
        stats = calendar_stats.compute(db.get_db(), uid, monday)
    assert [(w["weekday"], w["start"], w["end"], w["start_min"], w["minutes"]) for w in stats["focus_windows"]] == [
        ("Mon", "8:00 AM", "9:00 AM", 480, 60), ("Mon", "10:00 AM", "10:00 PM", 600, 720), ("Tue", "8:00 AM", "1:00 PM", 480, 300),
        ("Tue", "2:00 PM", "10:00 PM", 840, 480), ("Wed", "8:00 AM", "10:00 PM", 480, 840)]


def test_a_calendar_without_events_has_no_busiest_day(app, make_user):
    with app.app_context():
        assert calendar_stats.compute(db.get_db(), make_user())["busiest_day"] is None

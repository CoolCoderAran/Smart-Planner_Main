"""Universal .ics (no API keys) against real PostgreSQL: import with UID de-duplication backed by
a unique index, recurrence expansion, cancellations, hostile files, live subscriptions behind the
SSRF guard (stored encrypted, refreshed, failures reported without wiping events), and the
private feed (local events only, hashed token, rotation)."""
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import icalendar
import psycopg
import pytest

import calendar_engine as eng
import db
import secret_box
from calendar_providers import base
from calendar_providers import ics as icsmod
from support.calendar_fakes import vcal, vevent
from support.clock import days_ahead
from support.fakes import FakeResp

SOON = (datetime.now(timezone.utc) + timedelta(days=5)).strftime("%Y%m%d")
FEED = vcal(vevent("a1@canvas", "Essay 2 due", f"{SOON}T235900Z", f"{SOON}T235900Z"),
            vevent("a2@canvas", "Quiz 4", f"{SOON}T150000Z", f"{SOON}T160000Z", "DESCRIPTION:Chapters 3\\n4\r\nLOCATION:Hall B\r\n"))


@pytest.fixture(scope="module")
def s(provider_env, app, make_user, sql):
    uid = make_user("America/New_York")

    def imp(text, name="Imported .ics"):
        with app.app_context():
            c = db.get_db()
            r = eng.import_ics_text(c, uid, text, name)
            c.commit()
            return r

    return SimpleNamespace(uid=uid, imp=imp,
                           rows=lambda: sql("SELECT * FROM events WHERE user_id = %s AND provider = 'ics' ORDER BY start_time, id", uid))


class TestImport:
    def test_first_import_creates_real_rows_with_mapped_fields(self, s):
        r1 = s.imp(FEED)
        assert r1["created"] == 2 and r1["total"] == 2 and len(s.rows()) == 2
        assert all(r["is_sample"] is False and r["provider"] == "ics" and r["source"] == "ics" and r["external_id"]
                   and r["etag"] and r["sync_status"] == "synced" for r in s.rows())
        assert any(r["description"] == "Chapters 3\n4" and r["location"] == "Hall B" for r in s.rows())

    def test_reimporting_dedups_by_uid_and_updates_in_place(self, s):
        r2 = s.imp(FEED)
        assert r2["created"] == 0 and r2["unchanged"] == 2 and len(s.rows()) == 2
        changed = FEED.replace("Essay 2 due", "Essay 2 due (extended)")
        r3 = s.imp(changed)
        assert r3["updated"] == 1 and r3["unchanged"] == 1 and len(s.rows()) == 2
        assert any(r["title"] == "Essay 2 due (extended)" for r in s.rows())
        ids = sorted(r["id"] for r in s.rows())
        s.imp(FEED)
        assert sorted(r["id"] for r in s.rows()) == ids                                    # stable row ids

    def test_a_unique_index_backs_the_dedup_even_for_racing_writers(self, s, sql):
        assert sql.one("SELECT 1 AS x FROM pg_indexes WHERE indexname = 'idx_events_connection_external'") is not None
        row = s.rows()[0]
        with db.get_pool().connection() as c:
            with pytest.raises(psycopg.errors.UniqueViolation) as info:
                c.execute("INSERT INTO events (user_id,title,start_time,end_time,connection_id,external_id) "
                          "VALUES (%s,'dup','2026-12-30 10:00:00','2026-12-30 11:00:00',%s,%s)",
                          (s.uid, row["connection_id"], row["external_id"]))
        assert "idx_events_connection_external" in str(info.value)

    def test_recurrence_cancellations_and_hostile_input(self, s, sql):
        rec = vcal(vevent("weekly@uni", "Chem lecture", f"{SOON}T140000Z", f"{SOON}T145000Z", "RRULE:FREQ=WEEKLY;COUNT=4\r\n"))
        s.imp(rec)
        inst = [r for r in s.rows() if r["title"] == "Chem lecture"]
        assert len(inst) == 4 and len({r["external_id"] for r in inst}) == 4
        assert s.imp(rec)["created"] == 0 and len([r for r in s.rows() if r["title"] == "Chem lecture"]) == 4
        s.imp(vcal(vevent("a2@canvas", "Quiz 4", f"{SOON}T150000Z", f"{SOON}T160000Z", "STATUS:CANCELLED\r\n")))
        assert sql.scalar("SELECT is_deleted FROM events WHERE user_id = %s AND title = 'Quiz 4'", s.uid) == 1
        mixed = s.imp(vcal(vevent("ok@x", "Good one", f"{SOON}T100000Z", f"{SOON}T110000Z"),
                           "BEGIN:VEVENT\r\nSUMMARY:no start\r\nEND:VEVENT\r\n"))
        assert mixed["created"] == 1 and mixed["skipped"] >= 1
        for bad in ("not a calendar", "BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nDTSTART:garbage\r\nEND:VEVENT"):
            with pytest.raises(base.ProviderError) as info:
                s.imp(bad)
            assert info.value.code == "invalid_ics"
        s.imp(vcal(vevent("x@x", "Title\x00with\x07controls" + "A" * 400, f"{SOON}T100000Z", f"{SOON}T110000Z",
                          "DESCRIPTION:" + "B" * 5000 + "\r\n")))
        t = sql.one("SELECT title, description FROM events WHERE user_id = %s AND external_id = 'x@x'", s.uid)
        assert "\x00" not in t["title"] and "\x07" not in t["title"] and len(t["title"]) <= 255 and len(t["description"]) <= 2000
        assert sql.scalar("SELECT COUNT(*) FROM events WHERE user_id = %s AND provider = 'ics' AND is_sample", s.uid) == 0


@pytest.fixture
def public_dns(monkeypatch):
    monkeypatch.setattr(icsmod.socket, "getaddrinfo", lambda host, port, **kw: [(2, 1, 6, "", ("93.184.216.34", port))])
    monkeypatch.delenv("ICS_ALLOW_PRIVATE_HOSTS", raising=False)


def test_refreshing_takes_the_same_few_queries_for_any_size(app, make_user, statements):
    """Regression: a followed calendar with 5,000 events took 5,003 queries every few minutes, although nothing had changed."""
    queries = []
    for size in (2, 50):
        uid = make_user()
        feed = vcal(*(vevent(f"c{n}@x", f"Class {n}", f"{SOON}T10{n:02d}00Z", f"{SOON}T110000Z") for n in range(size)))
        with app.app_context():
            conn = db.get_db()
            assert eng.import_ics_text(conn, uid, feed)["created"] == size
            statements.clear()
            assert eng.import_ics_text(conn, uid, feed)["unchanged"] == size
            queries.append(len(statements))
    assert queries[0] == queries[1]


def test_an_event_that_is_listed_twice_ends_up_the_way_the_last_entry_says(app, make_user):
    start, end = days_ahead(5), days_ahead(6)
    draft = base.RemoteEvent("x1", "Draft", start_time=start, end_time=end, etag="1")
    listed = [draft, replace(draft, title="Final", etag="2"), replace(draft, title="Final", etag="2"), replace(draft, deleted=True), draft]
    with app.app_context():
        conn, uid = db.get_db(), make_user()
        connection = conn.execute("SELECT * FROM calendar_connections WHERE id = %s", (eng.create_connection(conn, uid, "ics", "k"),)).fetchone()
        outcomes = list(eng._apply_all(conn, uid, connection, listed, eng._now()))
        assert outcomes == ["created", "updated", "unchanged", "deleted", "unchanged"]
        row = conn.execute("SELECT title, is_deleted FROM events WHERE user_id = %s", (uid,)).fetchone()
        assert (row["title"], row["is_deleted"]) == ("Final", 1)


def test_a_live_subscription_is_fetched_refreshed_and_kept_safe(s, app, sql, monkeypatch, public_dns):
    served = {"body": vcal(vevent("sub1@uni", "Seminar", f"{SOON}T170000Z", f"{SOON}T180000Z"),
                           vevent("sub2@uni", "Office hours", f"{SOON}T120000Z", f"{SOON}T130000Z")), "status": 200}
    monkeypatch.setattr(base.http, "request", lambda method, url, **kw: FakeResp(served["status"], None, headers={},
                                                                               content=served["body"].encode()))
    with app.app_context():
        c = db.get_db()
        res = eng.subscribe_ics_url(c, s.uid, "webcal://university.example/feeds/abc123.ics", "University")
        c.commit()
    sub = sql.one("SELECT * FROM calendar_connections WHERE user_id = %s AND provider = 'ics' AND source_url_enc IS NOT NULL",
                  s.uid)
    assert res["status"] == "ok" and res["pulled"] == 2 and sub["status"] == "connected"
    assert "university.example" not in str(sub) and secret_box.decrypt(sub["source_url_enc"]).startswith("https://university.example")
    with app.app_context():
        pubs = json.dumps(eng.list_connections(db.get_db(), s.uid))
    assert "abc123" not in pubs and "university.example" not in pubs

    served["body"] = vcal(vevent("sub1@uni", "Seminar (moved)", f"{SOON}T170000Z", f"{SOON}T183000Z"))
    with app.app_context():
        res = eng.sync_connection(db.get_db(), s.uid, sub["id"])
    assert res["pulled"] == 1 and res["deleted"] == 1
    assert sql.scalar("SELECT title FROM events WHERE user_id = %s AND external_id = 'sub1@uni'", s.uid) == "Seminar (moved)"
    assert sql.scalar("SELECT is_deleted FROM events WHERE user_id = %s AND external_id = 'sub2@uni'", s.uid) == 1

    served["status"] = 404
    with app.app_context():
        res = eng.sync_connection(db.get_db(), s.uid, sub["id"])
    assert res["status"] == "error" and sql.scalar("SELECT status FROM calendar_connections WHERE id = %s", sub["id"]) == "error"
    assert sql.scalar("SELECT is_deleted FROM events WHERE user_id = %s AND external_id = 'sub1@uni'", s.uid) == 0

    served["status"], served["body"] = 200, "<html>maintenance</html>"
    with app.app_context():
        res = eng.sync_connection(db.get_db(), s.uid, sub["id"])
    assert res["status"] == "error"                                                        # an HTML page never wipes events
    assert sql.scalar("SELECT is_deleted FROM events WHERE user_id = %s AND external_id = 'sub1@uni'", s.uid) == 0


def test_the_private_feed_holds_local_events_only_behind_a_hashed_token(s, app, sql, add_event):
    add_event(s.uid, "My own study block", days_ahead(19, "15:00"), days_ahead(19, "16:00"), desc="x, y; z", loc="Library")
    add_event(s.uid, "AI planned session", days_ahead(20, "15:00"), days_ahead(20, "16:00"), source="ai")
    add_event(s.uid, "SAMPLE class", days_ahead(21, "09:00"), days_ahead(21, "09:50"), is_sample=True)
    gone = add_event(s.uid, "Deleted one", days_ahead(22, "09:00"), days_ahead(22, "09:50"))
    sql("UPDATE events SET is_deleted = 1 WHERE id = %s", gone)
    add_event(s.uid, "Imported from Google", days_ahead(23, "09:00"), days_ahead(23, "09:50"), source="google")
    add_event(s.uid, "Reading week", days_ahead(27)[:10], days_ahead(28)[:10], all_day=1)
    with app.app_context():
        c = db.get_db()
        tok1, tok1b = eng.ensure_feed_token(c, s.uid), eng.ensure_feed_token(c, s.uid)
        feed = eng.feed_events(c, s.uid)
    assert len(tok1) >= 40 and tok1 == tok1b
    row = sql.one("SELECT * FROM calendar_feeds WHERE user_id = %s", s.uid)
    assert tok1 not in str(row) and row["token_hash"] == secret_box.digest(tok1)
    titles = {e["title"] for e in feed}
    assert {"My own study block", "AI planned session", "Reading week"} <= titles
    assert not ({"SAMPLE class", "Deleted one", "Imported from Google", "Essay 2 due (extended)"} & titles)
    cal = icalendar.Calendar.from_ical(icsmod.build_ics(feed, "Syllabix"))
    vs = list(cal.walk("VEVENT"))
    assert len(vs) == len(feed) and all(str(v["UID"]).startswith("sp-") and str(v["UID"]).endswith("@smartplanner") for v in vs)
    assert any(not hasattr(v["DTSTART"].dt, "hour") for v in vs)                           # all-day as DATE
    assert any(str(v["SUMMARY"]) == "My own study block" and v["DTSTART"].dt.tzinfo is not None for v in vs)
    assert any(str(v.get("DESCRIPTION")) == "x, y; z" for v in vs)
    with app.app_context():
        c = db.get_db()
        assert eng.user_for_feed_token(c, tok1) == s.uid
        assert eng.user_for_feed_token(c, tok1 + "x") is None and eng.user_for_feed_token(c, "") is None
        tok2 = eng.rotate_feed_token(c, s.uid)
        assert tok2 != tok1 and eng.user_for_feed_token(c, tok1) is None and eng.user_for_feed_token(c, tok2) == s.uid


# --------------------------------------------------------------------------- uploaded files are calendars of their own
def _calendar(name, *events):
    text = vcal(*events)
    return text.replace("BEGIN:VCALENDAR\r\n", f"BEGIN:VCALENDAR\r\nX-WR-CALNAME:{name}\r\n", 1) if name else text


@pytest.fixture
def upload(provider_env, app, make_user, sql):
    """``upload(text, name)`` for one student -> the result; ``.calendars()`` what they have now."""
    uid = make_user("America/New_York")

    def run(text, name="Imported calendar"):
        with app.app_context():
            return eng.import_ics_text(db.get_db(), uid, text, name)
    run.uid = uid
    run.calendars = lambda: sql("""SELECT c.display_name AS name, c.status, COUNT(e.id) AS events FROM calendar_connections c
                                     LEFT JOIN events e ON e.connection_id = c.id WHERE c.user_id = %s GROUP BY c.id ORDER BY c.id""", uid)
    return run


def test_every_file_is_a_calendar_of_its_own(upload):
    """Regression: a timetable, work shifts and Canvas ended up as one calendar with the name of the last file."""
    lesson = vevent("a1", "Chemistry", f"{SOON}T140000Z", f"{SOON}T150000Z")
    upload(_calendar("School timetable", lesson))
    upload(_calendar("", vevent("b1", "Cafe shift", f"{SOON}T210000Z", f"{SOON}T230000Z")), "work")
    assert upload.calendars() == [{"name": "School timetable", "status": "connected", "events": 1}, {"name": "work", "status": "connected", "events": 1}]
    more = upload(_calendar("School timetable", lesson.replace("Chemistry", "Chemistry B"), vevent("a2", "Biology", f"{SOON}T160000Z", f"{SOON}T170000Z")))
    assert (more["updated"], more["created"]) == (1, 1)                                 # a newer export of the first one
    assert [c["events"] for c in upload.calendars()] == [2, 1]


def test_a_file_without_events_makes_no_calendar(upload):
    result = upload(vcal())
    assert (result["total"], result["connection_id"]) == (0, None) and upload.calendars() == []


def test_there_is_a_limit_for_files_too(upload, monkeypatch):
    monkeypatch.setattr(eng, "MAX_UPLOADS", 1)
    first = _calendar("One", vevent("a1", "Chemistry", f"{SOON}T140000Z", f"{SOON}T150000Z"))
    upload(first)
    with pytest.raises(base.ProviderError, match="up to 1 imported calendars"):
        upload(_calendar("Two", vevent("b1", "Shift", f"{SOON}T140000Z", f"{SOON}T150000Z")))
    assert upload(first)["unchanged"] == 1                                              # the same one again is no new calendar


def test_a_file_never_turns_into_an_error_by_itself(upload, app, sql):
    """Regression: the next visit tried to refresh it, found no link and said "Error" and "Retry"."""
    upload(_calendar("Canvas", vevent("a1", "Essay", f"{SOON}T140000Z", f"{SOON}T150000Z")))
    with app.app_context():
        conn = db.get_db()
        eng._last_auto.clear()
        assert eng.opportunistic_sync(conn, upload.uid) == [] and eng.sync_all(conn, upload.uid) == []
        (calendar,) = eng.list_connections(conn, upload.uid)
        assert eng.sync_connection(conn, upload.uid, calendar["id"]) is None
    assert (calendar["status"], calendar["is_file"], calendar["last_error"]) == ("connected", True, None) and calendar["last_synced_at"]
    assert sql("SELECT 1 FROM sync_history WHERE user_id = %s", upload.uid) == []


@pytest.mark.parametrize("line, name", [
    ("X-WR-CALNAME:Fall term", "Fall term"), ("X-WR-CALNAME;VALUE=TEXT:Biology\\, lab \\; fun", "Biology, lab ; fun"),
    ("x-wr-calname:A name that goes\r\n  on here", "A name that goes on here"), ("X-WR-CALNAME:Two\\nlines", "Two lines"),
    ("X-WR-CALNAME:", ""), ("PRODID:-//x", ""), ("BEGIN:VEVENT\r\nX-WR-CALNAME:Not the calendar's\r\nEND:VEVENT", ""),
])
def test_a_calendar_is_called_what_its_file_says(line, name):
    assert icsmod.calendar_name(f"BEGIN:VCALENDAR\r\nVERSION:2.0\r\n{line}\r\nEND:VCALENDAR\r\n") == name

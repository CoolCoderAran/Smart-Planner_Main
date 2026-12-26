"""Removing a calendar, and connecting it again. What came from there goes from Syllabix, what the student made here stays,
and in the other calendar nothing changes. The pages and the privacy policy say the same."""
from types import SimpleNamespace

import pytest

import calendar_engine as eng
import db
from calendar_providers import base
from calendar_providers import google as gp
from support.calendar_fakes import GOOGLE_ACCESS, GOOGLE_REFRESH, FakeGoogle, unique_id
from support.clock import days_ahead


def iso(days, hhmm):
    return days_ahead(days, hhmm).replace(" ", "T") + "Z"


@pytest.fixture
def world(client, app, sql, monkeypatch, add_event):
    """A student with Google connected. ``made(title)`` is an event of their own, sent there; ``google.seed`` one of Google's."""
    for name, value in {"GOOGLE_CLIENT_ID": "x", "GOOGLE_CLIENT_SECRET": "x", "CALENDAR_SYNC_INLINE": "1"}.items():
        monkeypatch.setenv(name, value)
    google = FakeGoogle()
    monkeypatch.setattr(base.http, "request", google.request)
    w = SimpleNamespace(client=client, google=google)

    def connect(provider="google", calendar="primary", can_write=True):
        with app.app_context():
            w.connection = eng.create_connection(
                db.get_db(), client.user_id, provider, calendar, access_token=google.valid_access,
                refresh_token=GOOGLE_REFRESH, expires_in=3600, scope=gp.SCOPES, can_write=can_write)
        return w.connection

    def sync(trigger="manual"):
        with app.app_context():
            result = eng.sync_connection(db.get_db(), client.user_id, w.connection, trigger)
            assert result["status"] == "ok", result
            return result

    def made(title, source="calendar", day=2, **cols):
        event = add_event(client.user_id, title, days_ahead(day), days_ahead(day, "11:00"), source=source, **cols)
        changed(event, "create")
        return event

    def changed(event, op="update"):
        with app.app_context():
            conn = db.get_db()
            eng.after_local_change(conn, client.user_id, event, op)
            conn.commit()
            eng.push_pending(conn, client.user_id)

    def remove():
        r = client.delete(f"/api/calendar/connections/{w.connection}")
        assert r.status_code == 200 and r.get_json()["connections"] == []
    w.connect, w.sync, w.made, w.changed, w.remove = connect, sync, made, changed, remove
    w.event = lambda event: sql.one("SELECT * FROM events WHERE id = %s", event)
    w.titles = lambda: sorted(e["title"] for e in sql("SELECT title FROM events WHERE user_id = %s AND is_deleted = 0", client.user_id))
    w.everything = lambda: sql.scalar("SELECT count(*) FROM events WHERE user_id = %s", client.user_id)
    assert google.valid_access == GOOGLE_ACCESS
    connect()
    return w


@pytest.mark.parametrize("by", ["calendar page", "settings"])
def test_what_came_from_there_goes_and_what_was_made_here_stays(world, by):
    """Study blocks and events of one's own used to vanish as well, once a copy of them was in Google. Settings even said:
    "Events already imported stay in your calendar"."""
    world.google.seed(unique_id("lecture"), "Lecture", iso(1, "15:00"), iso(1, "16:00"))
    club, block = world.made("Chess club"), world.made("Study: Essay", source="ai")
    world.sync()
    assert world.titles() == ["Chess club", "Lecture", "Study: Essay"] and len(world.google.items) == 3
    there, writes = {i["id"]: i["status"] for i in world.google.items.values()}, len(world.google.writes)
    if by == "settings":
        assert world.client.post("/api/calendar/google/disconnect", json={}).status_code == 200
    else:
        world.remove()
    assert world.titles() == ["Chess club", "Study: Essay"]
    assert world.everything() == 2                                                    # no hidden copy of Google's events either
    assert {i["id"]: i["status"] for i in world.google.items.values()} == there       # and nothing has changed in Google
    for event in (club, block):
        row = world.event(event)
        assert (row["connection_id"], row["sync_status"], row["sync_error"], row["conflict_note"]) == (None, "local", None, None)
    world.changed(club)
    assert len(world.google.writes) == writes and world.event(club)["sync_status"] == "local"     # it isn't sent anywhere any more


def test_they_look_like_every_other_event_of_syllabix(world):
    event = world.made("Chess club")
    world.remove()
    [seen] = world.client.get(f"/api/calendar/feed?start={iso(0, '00:00')}&end={iso(9, '00:00')}").get_json()["feed"]
    assert seen["id"] == event and (seen["provider"], seen["connection_id"], seen["read_only"]) == ("local", None, False)


def test_what_still_waited_to_be_sent_waits_no_longer(world):
    world.google.fail_write = (500, "backendError")
    event = world.made("Chess club")
    assert world.event(event)["sync_status"] == "pending"
    world.remove()
    assert (world.event(event)["sync_status"], world.event(event)["sync_error"]) == ("local", None)      # it said "Syncing" for good


def test_connected_again_the_two_copies_are_one(world):
    block = world.made("Study: Essay", source="ai")
    world.google.seed(unique_id("lecture"), "Lecture", iso(1, "15:00"), iso(1, "16:00"))
    world.sync()
    world.remove()
    writes = len(world.google.writes)
    world.connect()
    world.sync()
    assert world.titles() == ["Lecture", "Study: Essay"] and len(world.google.items) == 2
    row = world.event(block)
    assert (row["connection_id"], row["sync_status"], row["is_deleted"]) == (world.connection, "synced", 0)
    assert len(world.google.writes) == writes                                         # there was nothing to send
    world.sync()
    assert world.titles() == ["Lecture", "Study: Essay"]


@pytest.mark.parametrize("newer", ["here", "there"])
def test_what_changed_in_between_the_newer_change_wins(world, sql, newer):
    event = world.made("Chess club")
    world.remove()
    [gid] = world.google.items
    if newer == "here":
        sql("UPDATE events SET title = 'Chess final', local_modified_at = now() at time zone 'utc' + interval '1 second' WHERE id = %s", event)
        world.google.items[gid]["location"] = "Room 4"
    else:
        world.google.items[gid]["summary"] = "Chess final"
        world.google._bump(world.google.items[gid])
    world.connect()
    world.sync()
    assert world.event(event)["title"] == world.google.items[gid]["summary"] == "Chess final"
    assert world.titles() == ["Chess final"] and world.event(event)["sync_status"] == "synced"


def test_a_calendar_that_may_only_be_read_has_the_last_word(world, sql):
    event = world.made("Chess club")
    world.remove()
    sql("UPDATE events SET title = 'Mine', local_modified_at = now() at time zone 'utc' + interval '1 second' WHERE id = %s", event)
    [item] = world.google.items.values()
    world.google._bump(item)
    world.connect(can_write=False)
    world.sync()
    assert (world.event(event)["title"], world.event(event)["sync_status"]) == ("Chess club", "synced")


def test_what_was_deleted_here_in_the_meantime_is_shown_as_it_is_there(world, sql):
    """Nothing is deleted in Google behind the student's back."""
    event = world.made("Chess club")
    world.remove()
    assert world.client.post(f"/api/calendar/events/delete/{event}", json={}).status_code == 200
    world.connect()
    world.sync()
    [item] = world.google.items.values()
    assert item["status"] == "confirmed" and world.titles() == ["Chess club"]
    assert world.event(event)["is_deleted"] == 1


def test_an_undone_delete_still_knows_its_copy(world):
    event = world.made("Chess club")
    world.remove()
    world.client.post(f"/api/calendar/events/delete/{event}", json={})
    assert world.client.post(f"/api/calendar/events/restore/{event}", json={}).status_code == 200
    world.connect()
    world.sync()
    assert world.titles() == ["Chess club"] and len(world.google.items) == 1


def test_another_calendar_gets_the_events_that_were_in_google(world, monkeypatch):
    """A student who moves from Google to Outlook. "Sync now" sends one's own events there, these as well."""
    event = world.made("Chess club")
    world.remove()
    writes = len(world.google.writes)
    provider = eng.get_provider("google")                       # any calendar will do; it only has to be another one
    monkeypatch.setattr(eng, "get_provider", lambda name: provider)
    world.google.items.clear()
    world.connect("microsoft", "outlook")
    world.sync("auto")
    assert len(world.google.writes) == writes                   # not before they are asked to
    world.sync()
    [item] = world.google.items.values()
    row = world.event(event)
    assert item["summary"] == "Chess club" and world.titles() == ["Chess club"]
    assert (row["provider"], row["connection_id"], row["external_id"]) == ("microsoft", world.connection, item["id"])


def test_an_event_that_is_gone_there_stays_here(world):
    """It isn't sent to Google once more either: the student may have deleted it there, or connected another account."""
    event = world.made("Chess club")
    world.remove()
    world.google.items.clear()
    world.connect()
    world.sync()
    assert world.titles() == ["Chess club"] and world.google.items == {} and world.event(event)["sync_status"] == "local"


def test_the_pages_say_what_happens(client, anon):
    settings, page = open(eng.__file__.replace("backend/calendar_engine.py", "static/settings.js")).read(), open(
        eng.__file__.replace("backend/calendar_engine.py", "static/calendar.js")).read()
    assert "What came from Google goes from Syllabix, what you made here stays" in settings
    assert "What came from it goes from Syllabix, what you made here stays" in page
    policy = " ".join(anon.get("/privacy").get_data(as_text=True).split())
    assert "and with them the events that came from it. What you made in Syllabix stays." in policy

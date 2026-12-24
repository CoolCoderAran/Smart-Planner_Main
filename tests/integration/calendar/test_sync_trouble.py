"""What goes wrong between two calendars, with every service: both sides change, one side deletes, two syncs run at
once, a server answers nonsense or not at all, one event is broken, the machine has no thread to spare. The rules:
nothing the student wrote disappears without a note, one bad event doesn't hold up the others, and what couldn't be
sent stays queued."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import icalendar
import pytest

import calendar_engine as eng
import db
from calendar_providers import base, google, microsoft
from calendar_providers.base import RemoteEvent
from support.calendar_fakes import GOOGLE_ACCESS, GOOGLE_REFRESH, FakeGoogle, FakeGraph, FakeICloud, unique_id
from support.clock import days_ahead

APPLE = ("student@icloud.com", "abcd-efgh-ijkl-mnop")
SERVICES = ("google", "microsoft", "apple")


class Linked(SimpleNamespace):
    """A student (``client``) whose calendar at ``service`` is connected."""

    def seed(self, title, day=3, hour=15, **extra):
        """An event in the other calendar; returns its id there."""
        begin, end = days_ahead(day, f"{hour}:00").replace(" ", "T"), days_ahead(day, f"{hour + 1}:00").replace(" ", "T")
        if self.name == "apple":
            return "https://p01-caldav.icloud.com" + self.service.add(unique_id("a"), title, *(t.translate({45: "", 58: ""}) + "Z" for t in (begin, end)), **extra)
        rid = unique_id(self.name)
        self.service.seed(rid, title, begin + ("Z" if self.name == "google" else ""), end + ("Z" if self.name == "google" else ""), **extra)
        return rid

    def edit_there(self, rid, title, minutes=0):
        """The student renames it on their phone, so many minutes from now."""
        when = datetime.now(timezone.utc) + timedelta(minutes=minutes)
        if self.name == "google":
            self.service.remote_edit(rid, summary=title, updated=when.strftime("%Y-%m-%dT%H:%M:%S.000Z"))
            self.service.items[rid]["updated"] = when.strftime("%Y-%m-%dT%H:%M:%S.000Z")
        elif self.name == "microsoft":
            self.service.items[rid]["subject"] = title
            self.service._bump(self.service.items[rid])
            self.service.items[rid]["lastModifiedDateTime"] = when.strftime("%Y-%m-%dT%H:%M:%S.0000000Z")
        else:
            path = self.path(rid)
            calendar = icalendar.Calendar.from_ical(self.service.res[path][0])
            event = calendar.walk("VEVENT")[0]
            for name, value in (("SUMMARY", title), ("LAST-MODIFIED", when)):
                event.pop(name, None)
                event.add(name, value)
            self.service.res[path][0] = calendar.to_ical().decode()
            self.service.touch(path)

    def delete_there(self, rid):
        if self.name == "google":
            self.service.remote_drop(rid)
        elif self.name == "microsoft":
            del self.service.items[rid]
        else:
            del self.service.res[self.path(rid)]

    @staticmethod
    def path(rid):
        return rid.removeprefix("https://p01-caldav.icloud.com").removeprefix("https://caldav.icloud.com")

    def title_there(self, rid):
        if self.name == "apple":
            return str(icalendar.Calendar.from_ical(self.service.res[self.path(rid)][0]).walk("VEVENT")[0]["SUMMARY"])
        return self.service.items[rid]["summary" if self.name == "google" else "subject"]

    def sync(self, trigger="auto"):
        with self.app.app_context():
            return eng.sync_connection(db.get_db(), self.client.user_id, self.cid, trigger)

    def push(self):
        with self.app.app_context():
            return eng.push_pending(db.get_db(), self.client.user_id)

    def event(self, rid):
        return self.sql.one("SELECT * FROM events WHERE connection_id = %s AND external_id = %s", self.cid, rid)

    def rename(self, event_id, title):
        """The student renames it here; it is queued, not sent yet."""
        self.sql("UPDATE events SET title = %s WHERE id = %s", title, event_id)
        with self.app.app_context():
            conn = db.get_db()
            eng.after_local_change(conn, self.client.user_id, event_id, "update")
            conn.commit()

    def connection(self):
        return self.sql.one("SELECT * FROM calendar_connections WHERE id = %s", self.cid)


@pytest.fixture
def connect(provider_env, app, sql, make_client, monkeypatch):
    """``connect("google")`` -> a new student with that calendar."""
    for name in ("MS_CLIENT_ID", "MS_CLIENT_SECRET"):
        monkeypatch.setenv(name, "x")

    def make(name):
        client = make_client("America/New_York")
        if name == "google":
            service, where = FakeGoogle(), "primary"
            access = dict(access_token=GOOGLE_ACCESS, refresh_token=GOOGLE_REFRESH, expires_in=3600, scope=google.SCOPES)
        elif name == "microsoft":
            service, where = FakeGraph(), "primary"
            access = dict(access_token=service.access, refresh_token=service.refresh, expires_in=3600, scope=microsoft.SCOPES)
        else:
            service, where = FakeICloud(*APPLE), "https://p01-caldav.icloud.com" + FakeICloud.CAL
            access = dict(credentials=dict(zip(("username", "password"), APPLE)))
        monkeypatch.setattr(base.http, "request", service.request)
        with app.app_context():
            cid = eng.create_connection(db.get_db(), client.user_id, name, where, display_name=name, can_write=True, **access)
        return Linked(app=app, sql=sql, client=client, name=name, service=service, cid=cid)
    return make


@pytest.fixture(params=SERVICES)
def linked(request, connect):
    return connect(request.param)


# --------------------------------------------------------------------------- both sides change
def test_an_edit_here_after_an_edit_there_wins_and_says_so(linked):
    rid = linked.seed("Lab")
    linked.sync()
    event = linked.event(rid)
    linked.edit_there(rid, "Lab (phone)", minutes=-10)
    linked.rename(event["id"], "Lab (mine)")
    linked.push()
    event = linked.event(rid)
    assert (event["title"], event["sync_status"], linked.title_there(rid)) == ("Lab (mine)", "synced", "Lab (mine)")
    assert "your newer edit was kept" in event["conflict_note"]


def test_an_edit_there_after_an_edit_here_wins_and_says_so(linked):
    rid = linked.seed("Lab")
    linked.sync()
    event = linked.event(rid)
    linked.rename(event["id"], "Lab (mine)")
    linked.edit_there(rid, "Lab (phone)", minutes=10)
    linked.push()
    event = linked.event(rid)
    assert (event["title"], event["sync_status"], linked.title_there(rid)) == ("Lab (phone)", "conflict", "Lab (phone)")
    assert "replaced your unsynced edit" in event["conflict_note"]
    dismissed = linked.client.post(f"/api/calendar/events/{event['id']}/dismiss-conflict").get_json()
    assert dismissed == {"dismissed": True} and linked.event(rid)["conflict_note"] is None


def test_an_event_deleted_there_while_it_was_edited_here_goes_with_a_note(linked):
    rid = linked.seed("Lab")
    linked.sync()
    event = linked.event(rid)
    linked.delete_there(rid)
    linked.rename(event["id"], "Lab (mine)")
    linked.push()
    event = linked.event(rid)
    assert event["is_deleted"] == 1 and "your edit was discarded" in event["conflict_note"]
    assert linked.sync()["status"] == "ok" and linked.event(rid)["is_deleted"] == 1


def test_a_conflict_far_ahead_does_not_delete_the_event(linked):
    """iCloud answers with the whole event, and only the next 180 days used to be read from it."""
    rid = linked.seed("Graduation", day=3)
    linked.sync()
    event = linked.event(rid)
    begin, end = days_ahead(300, "15:00"), days_ahead(300, "16:00")
    linked.sql("UPDATE events SET start_time = %s, end_time = %s WHERE id = %s", begin, end, event["id"])
    linked.rename(event["id"], "Graduation")
    linked.push()                                               # the student moves it to next year ...
    linked.edit_there(rid, "Graduation 🎓", minutes=-10)         # ... adds the emoji on the phone ...
    linked.rename(event["id"], "Graduation day")                # ... and a better title here
    linked.push()
    event = linked.event(rid)
    assert (event["is_deleted"], event["title"], event["start_time"]) == (0, "Graduation day", begin)
    assert linked.title_there(rid) == "Graduation day"


# --------------------------------------------------------------------------- two syncs at the same time
def test_two_syncs_that_find_the_same_new_event_make_one_event_and_one_task(connect):
    linked = connect("google")
    lab = RemoteEvent(unique_id("race"), "Lab", start_time=days_ahead(3, "15:00"), end_time=days_ahead(3, "16:00"), etag="1")
    with linked.app.app_context():
        conn = db.get_db()
        row, now, tz = linked.connection(), eng._now(), timezone.utc
        outcomes = [eng.apply_remote(conn, linked.client.user_id, row, lab, now, tz, known={}) for _ in range(2)]     # neither has seen it before
        conn.commit()
    assert outcomes == ["created", "unchanged"]
    tasks = linked.sql("SELECT id, title FROM planner_tasks WHERE user_id = %s", linked.client.user_id)
    assert tasks == [{"id": linked.event(lab.external_id)["planner_task_id"], "title": "Lab"}]


def test_a_pull_that_imports_our_own_new_event_before_we_have_its_id_leaves_one_copy(linked, add_event, monkeypatch):
    mine = add_event(linked.client.user_id, "Study group", days_ahead(4, "15:00"), days_ahead(4, "16:00"))
    linked.sql("UPDATE events SET sync_status = 'pending' WHERE id = %s", mine)
    provider = type(eng.get_provider(linked.name))
    real = provider.push_create

    def push_create(self, conn, event):
        result = real(self, conn, event)
        monkeypatch.setattr(provider, "push_create", real)
        linked.sync()                                           # in another thread, right now
        return result
    monkeypatch.setattr(provider, "push_create", push_create)
    linked.push()
    rows = linked.sql("SELECT id, title, sync_status FROM events WHERE user_id = %s AND is_deleted = 0", linked.client.user_id)
    assert rows == [{"id": mine, "title": "Study group", "sync_status": "synced"}]


# --------------------------------------------------------------------------- whole days
def test_an_event_can_become_a_whole_day_and_an_hour_again(linked):
    """Google merges a change into the event it has. A date next to a time is refused ("Invalid start time")."""
    rid = linked.seed("Field trip")
    linked.sync()
    event = linked.event(rid)["id"]
    day, following = days_ahead(5)[:10], days_ahead(6)[:10]
    for start, end, whole_day in ((day, following, 1), (f"{day} 15:00:00", f"{day} 17:00:00", 0)):
        linked.sql("UPDATE events SET start_time = %s, end_time = %s, is_all_day = %s WHERE id = %s", start, end, whole_day, event)
        linked.rename(event, f"Field trip {whole_day}")
        linked.push()
        row = linked.event(rid)
        assert (row["sync_status"], row["sync_error"]) == ("synced", None)
        linked.sql("UPDATE events SET etag = 'old', title = 'old' WHERE id = %s", event)          # so that the pull says what is there
        linked.sync()
        row = linked.event(rid)
        assert (row["title"], row["start_time"], row["end_time"], row["is_all_day"]) == (f"Field trip {whole_day}", start, end, whole_day)


# --------------------------------------------------------------------------- iCloud's own formats
def test_an_icloud_event_with_a_duration_can_be_edited(connect):
    """An event has an end or a duration. With both it is invalid, and the next sync would drop it."""
    linked = connect("apple")
    rid = linked.seed("Rowing")
    path = linked.path(rid)
    text = linked.service.res[path][0]
    end = next(line for line in text.splitlines() if line.startswith("DTEND"))
    linked.service.res[path][0] = text.replace(end, "DURATION:PT1H30M")
    linked.sync()
    event = linked.event(rid)
    assert event["end_time"].endswith("16:30:00")
    linked.rename(event["id"], "Rowing practice")
    linked.push()
    sent = icalendar.Calendar.from_ical(linked.service.res[path][0]).walk("VEVENT")[0]
    assert "DURATION" not in sent and sent["DTEND"].dt.strftime("%H:%M") == "16:30" and str(sent["SUMMARY"]) == "Rowing practice"
    linked.sync()
    assert linked.event(rid)["is_deleted"] == 0


def test_an_icloud_event_that_cannot_be_read_right_now_is_kept(connect):
    linked = connect("apple")
    broken, fine = linked.seed("Rowing", day=3), linked.seed("Lab", day=4)
    linked.sync()
    good = linked.service.res[linked.path(broken)][0]
    linked.service.res[linked.path(broken)][0] = good.replace("VCALENDAR", "VCALENDER")
    linked.edit_there(fine, "Lab 2")
    linked.sync()
    assert linked.event(broken)["is_deleted"] == 0 and linked.event(fine)["title"] == "Lab 2"
    linked.service.res[linked.path(broken)][0] = good
    linked.edit_there(broken, "Rowing 2")
    linked.sync()
    assert linked.event(broken)["title"] == "Rowing 2"


# --------------------------------------------------------------------------- the machine itself
def test_an_event_is_saved_even_if_there_is_no_thread_to_send_it(connect, monkeypatch):
    linked = connect("google")
    monkeypatch.setenv("CALENDAR_SYNC_INLINE", "0")

    def no_thread(_self):
        raise RuntimeError("can't start new thread")
    with monkeypatch.context() as busy:
        busy.setattr(eng.threading.Thread, "start", no_thread)
        r = linked.client.post("/api/calendar/events/add", json={"title": "Lab", "start_time": days_ahead(3)[:10] + "T10:00",
                                                                 "end_time": days_ahead(3)[:10] + "T11:00"})
    assert r.status_code == 201 and linked.service.writes == []
    eng.wait_for_pending()                                      # nobody waits for a thread that never ran
    linked.sync()
    assert linked.sql.scalar("SELECT sync_status FROM events WHERE id = %s", r.get_json()["event_id"]) == "synced"
    assert [w[1]["summary"] for w in linked.service.writes] == ["Lab"]

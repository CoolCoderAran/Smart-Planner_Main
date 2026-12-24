"""What goes wrong between two calendars, with every service: both sides change, one side deletes, two syncs run at
once, a server answers nonsense or not at all, one event is broken, the machine has no thread to spare. The rules:
nothing the student wrote disappears without a note, one bad event doesn't hold up the others, and what couldn't be
sent stays queued."""
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import icalendar
import pytest

import calendar_engine as eng
import db
from calendar_providers import base, google, microsoft
from calendar_providers.base import RemoteEvent
from support.calendar_fakes import GOOGLE_ACCESS, GOOGLE_REFRESH, FakeGoogle, FakeGraph, FakeICloud, unique_id, vcal, vevent
from support.clock import days_ahead
from support.fakes import FakeResp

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

    def titles_there(self):
        if self.name == "apple":
            return [self.title_there(path) for path in self.service.res]
        return [item["summary" if self.name == "google" else "subject"] for item in self.service.items.values()
                if item.get("status") != "cancelled" and "@removed" not in item]

    def sync(self, trigger="auto"):
        with self.app.app_context():
            return eng.sync_connection(db.get_db(), self.client.user_id, self.cid, trigger)

    def push(self):
        with self.app.app_context():
            return eng.push_pending(db.get_db(), self.client.user_id)

    def send(self):
        """What happens after an edit in the browser: a worker sends the queue."""
        eng.schedule_push(self.client.user_id)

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


def test_an_event_cancelled_at_google_while_it_was_edited_here_goes_with_a_note(connect):
    """Google keeps cancelled events for a while, so the answer is "it has changed" and not "it is gone"."""
    linked = connect("google")
    rid = linked.seed("Lab")
    linked.sync()
    linked.service.remote_cancel(rid)
    linked.rename(linked.event(rid)["id"], "Lab (mine)")
    linked.push()
    event = linked.event(rid)
    assert (event["is_deleted"], event["conflict_note"]) == (1, "Deleted on Google Calendar; your edit was discarded.")
    assert linked.titles_there() == []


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
    provider = eng.get_provider(linked.name)
    real, window = type(provider).push_create, base.Window.default()

    def push_create(self, conn, event):
        result = real(self, conn, event)
        with linked.app.app_context():                          # another thread is just reading that calendar
            other = db.get_db()
            row, theirs = eng.load_connection(other, linked.client.user_id, linked.cid)
            eng._apply_pull(other, linked.client.user_id, row, theirs, provider.pull(theirs, window), {}, eng._new_stats())
        return result
    monkeypatch.setattr(type(provider), "push_create", push_create)
    linked.push()
    rows = linked.sql("SELECT id, title, sync_status FROM events WHERE user_id = %s AND is_deleted = 0", linked.client.user_id)
    assert rows == [{"id": mine, "title": "Study group", "sync_status": "synced"}]
    assert linked.sql("SELECT title FROM planner_tasks WHERE user_id = %s", linked.client.user_id) == []      # nor a task for the copy


def test_an_event_added_while_the_other_calendar_is_being_read_stays(linked, monkeypatch):
    """It isn't in the list that was on its way by then, and what is missing from a full list used to be deleted here."""
    linked.seed("Lab")
    provider = type(eng.get_provider(linked.name))
    real, added = provider.pull, []

    def pull(self, conn, window):
        listed = real(self, conn, window)
        added.append(linked.client.post("/api/calendar/events/add", json={
            "title": "Study group", "start_time": days_ahead(4)[:10] + "T10:00", "end_time": days_ahead(4)[:10] + "T11:00"}).get_json()["event_id"])
        monkeypatch.setattr(provider, "pull", real)
        return listed
    monkeypatch.setattr(provider, "pull", pull)
    linked.sync()

    def mine():
        return linked.sql.one("SELECT is_deleted, sync_status FROM events WHERE id = %s", added[0])
    assert mine() == {"is_deleted": 0, "sync_status": "synced"} and sorted(linked.titles_there()) == ["Lab", "Study group"]
    linked.sync()
    assert mine()["is_deleted"] == 0 and linked.sql.scalar("SELECT COUNT(*) FROM events WHERE user_id = %s", linked.client.user_id) == 2


def test_an_event_moved_into_the_synced_days_while_they_are_being_read_stays(linked, monkeypatch):
    rid = linked.seed("Exam", day=3)
    linked.sync()
    event = linked.event(rid)
    linked.sql("UPDATE events SET start_time = %s, end_time = %s WHERE id = %s", days_ahead(300, "15:00"), days_ahead(300, "16:00"), event["id"])
    provider = type(eng.get_provider(linked.name))

    def pull(self, conn, _window):                              # the list has nothing in the next 180 days ...
        assert linked.client.post(f"/api/calendar/events/update/{event['id']}", json={
            "title": "Exam", "start_time": days_ahead(4)[:10] + "T10:00", "end_time": days_ahead(4)[:10] + "T11:00"}).status_code == 200
        return base.PullResult(events=[], full=True)            # ... and now there is something
    with monkeypatch.context() as reading:
        reading.setattr(provider, "pull", pull)
        linked.sync()
    assert linked.event(rid)["is_deleted"] == 0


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
def test_one_class_of_an_icloud_series_is_hidden_here_only(connect):
    linked = connect("apple")
    rid = linked.seed("Weekly class", extra="RRULE:FREQ=WEEKLY;COUNT=3\r\n")
    linked.sync()
    first, *others = [r["id"] for r in linked.sql("SELECT id FROM events WHERE connection_id = %s ORDER BY start_time", linked.cid)]
    assert len(others) == 2 and linked.client.post(f"/api/calendar/events/delete/{first}").status_code == 200
    linked.sync()
    rows = {r["id"]: r for r in linked.sql("SELECT id, is_deleted, sync_status FROM events WHERE connection_id = %s", linked.cid)}
    assert rows[first]["is_deleted"] == 1 and {rows[i]["is_deleted"] for i in others} == {0} and rows[first]["sync_status"] == "synced"
    assert linked.title_there(rid) == "Weekly class"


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


@pytest.mark.parametrize("text, damage", [("VCALENDAR", "VCALENDER"), ("SUMMARY:", "DTEND:soon\r\nSUMMARY:")], ids=["whole file", "one line"])
def test_an_icloud_event_that_cannot_be_read_right_now_is_kept(connect, text, damage):
    linked = connect("apple")
    broken, fine = linked.seed("Rowing", day=3), linked.seed("Lab", day=4)
    linked.sync()
    good = linked.service.res[linked.path(broken)][0]
    linked.service.res[linked.path(broken)][0] = good.replace(text, damage)
    linked.edit_there(fine, "Lab 2")
    linked.sync()
    assert linked.event(broken)["is_deleted"] == 0 and linked.event(fine)["title"] == "Lab 2"
    linked.service.res[linked.path(broken)][0] = good
    linked.edit_there(broken, "Rowing 2")
    linked.sync()
    assert linked.event(broken)["title"] == "Rowing 2"


def test_a_conflict_with_an_icloud_event_that_cannot_be_read_is_not_a_deletion(connect):
    linked = connect("apple")
    rid = linked.seed("Rowing")
    linked.sync()
    path = linked.path(rid)
    linked.service.res[path][0] = linked.service.res[path][0].replace("SUMMARY:", "DTEND:soon\r\nSUMMARY:")
    linked.service.touch(path)
    linked.rename(linked.event(rid)["id"], "Rowing practice")
    linked.push()
    event = linked.event(rid)
    assert (event["is_deleted"], event["title"], event["sync_status"]) == (0, "Rowing practice", "pending") and "couldn't be read" in event["sync_error"]


def test_a_feed_event_that_cannot_be_read_right_now_is_kept(client, app, monkeypatch, sql):
    """The rest of the feed goes on, and so does this event as soon as somebody repairs it."""
    monkeypatch.setenv("ICS_ALLOW_PRIVATE_HOSTS", "1")
    day = days_ahead(3)[:10].replace("-", "")
    lab, essay, exam = (vevent(title.lower(), title, f"{day}T100000Z", f"{day}T110000Z") for title in ("Lab", "Essay", "Exam"))
    feeds = iter([vcal(lab, essay, exam), vcal(lab.replace("DTEND", "DTEND:soon\r\nDTEND"), essay.replace("Essay", "Essay 2")), vcal(lab.replace("Lab", "Lab 2"), essay)])
    monkeypatch.setattr(base.http, "request", lambda *a, **kw: FakeResp(200, content=next(feeds).encode()))

    def titles():
        return [r["title"] for r in sql("SELECT title FROM events WHERE user_id = %s AND is_deleted = 0 ORDER BY title", client.user_id)]
    with app.app_context():
        cid = eng.subscribe_ics_url(db.get_db(), client.user_id, "https://school.example/feed.ics")["connection_id"]
        assert titles() == ["Essay", "Exam", "Lab"]
        eng.sync_connection(db.get_db(), client.user_id, cid)
        assert titles() == ["Essay 2", "Lab"]                                   # the exam is gone, the lab can't be read
        eng.sync_connection(db.get_db(), client.user_id, cid)
        assert titles() == ["Essay", "Lab 2"]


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


# --------------------------------------------------------------------------- while an event is on its way
def interrupt(monkeypatch, linked, name, happens):
    """``happens()`` once, in the middle of the first call of ``push_create`` or ``push_update``."""
    provider = type(eng.get_provider(linked.name))
    real = getattr(provider, name)

    def push(self, conn, event):
        monkeypatch.setattr(provider, name, real)
        happens()
        return real(self, conn, event)
    monkeypatch.setattr(provider, name, push)


def test_an_edit_while_the_last_one_is_being_sent_is_sent_too(linked, monkeypatch):
    """Somebody drags an event and adjusts it a second later. The server needs about that long to answer."""
    rid = linked.seed("Lab")
    linked.sync()
    event = linked.event(rid)
    linked.rename(event["id"], "Lab 1")
    interrupt(monkeypatch, linked, "push_update", lambda: linked.rename(event["id"], "Lab 2"))
    linked.send()
    linked.send()
    assert (linked.event(rid)["title"], linked.title_there(rid)) == ("Lab 2", "Lab 2")
    assert linked.event(rid)["sync_status"] == "synced"


def test_an_event_deleted_while_it_is_being_created_there_is_deleted_there(linked, add_event, monkeypatch):
    mine = add_event(linked.client.user_id, "Oops", days_ahead(4, "15:00"), days_ahead(4, "16:00"))
    linked.sql("UPDATE events SET sync_status = 'pending' WHERE id = %s", mine)
    interrupt(monkeypatch, linked, "push_create", lambda: linked.client.post(f"/api/calendar/events/delete/{mine}"))
    linked.send()
    linked.send()
    assert linked.titles_there() == [] and linked.sql.scalar("SELECT is_deleted FROM events WHERE id = %s", mine) == 1


def test_two_senders_at_once_create_one_copy(linked, add_event, monkeypatch):
    """The background worker is sending a new event when the student presses Sync."""
    add_event(linked.client.user_id, "Study group", days_ahead(4, "15:00"), days_ahead(4, "16:00"))
    linked.sql("UPDATE events SET sync_status = 'pending' WHERE user_id = %s", linked.client.user_id)
    other = threading.Thread(target=linked.push)

    def start():
        other.start()
        other.join(0.4)                     # the time it would need to send the event, too (it has to wait for us)
    interrupt(monkeypatch, linked, "push_create", start)
    linked.push()
    other.join(20)
    assert linked.titles_there() == ["Study group"]


def test_a_worker_that_finishes_does_not_sign_off_the_next_one(connect, monkeypatch):
    """Otherwise a third one starts while the second is still sending: two at once."""
    linked, sending, most, come = connect("google"), [], [], threading.Event()
    user, workers = linked.client.user_id, []

    def push_pending(_conn, _user, trigger):
        sending.append(1)
        most.append(len(sending))
        if len(workers) == 1:
            come.wait(10)                   # the second one takes its time
        sending.pop()

    class Lock:
        """The first worker has just signed off. Before it does anything else, somebody edits an event."""
        def __enter__(self):
            real.acquire()

        def __exit__(self, *_exc):
            finished = most and not workers and user not in eng._running
            real.release()
            if finished:
                workers.append(threading.Thread(target=eng._push_worker, args=(user,)))
                workers[0].start()
                while len(most) < 2:
                    threading.Event().wait(0.005)
    real = eng._state_lock
    monkeypatch.setattr(eng, "push_pending", push_pending)
    monkeypatch.setattr(eng, "_state_lock", Lock())
    eng._push_worker(user)
    third = threading.Thread(target=eng._push_worker, args=(user,))
    third.start()
    third.join(0.4)
    come.set()
    workers[0].join(10)
    third.join(10)
    assert max(most) == 1 and user not in eng._running and user not in eng._dirty


def test_a_sender_that_cannot_wait_any_longer_leaves_the_queue_alone(connect, add_event, monkeypatch):
    linked = connect("google")
    mine = add_event(linked.client.user_id, "Study group", days_ahead(4, "15:00"), days_ahead(4, "16:00"))
    linked.sql("UPDATE events SET sync_status = 'pending' WHERE id = %s", mine)
    monkeypatch.setattr(eng, "MANUAL_SYNC_SECONDS", 0.05)
    with db.get_pool().connection() as another_process, eng._only_sender(another_process, linked.client.user_id):
        assert linked.push() == {} and linked.service.writes == []
    assert linked.push()[linked.cid]["pushed"] == 1


# --------------------------------------------------------------------------- what cannot be sent stays queued
def test_changes_wait_until_the_calendar_is_connected_again(linked):
    rid = linked.seed("Lab")
    linked.sync()
    event = linked.event(rid)["id"]
    linked.sql("UPDATE calendar_connections SET status = 'needs_reauth' WHERE id = %s", linked.cid)
    linked.rename(event, "Lab 2")
    linked.send()
    assert (linked.event(rid)["sync_status"], linked.title_there(rid)) == ("pending", "Lab")
    linked.sql("UPDATE calendar_connections SET status = 'connected' WHERE id = %s", linked.cid)
    linked.send()
    assert (linked.event(rid)["sync_status"], linked.title_there(rid)) == ("synced", "Lab 2")


def test_a_conflict_that_cannot_be_looked_at_right_now_is_decided_later(linked, monkeypatch):
    rid = linked.seed("Lab")
    linked.sync()
    event = linked.event(rid)["id"]
    linked.edit_there(rid, "Lab (phone)", minutes=-10)
    linked.rename(event, "Lab (mine)")
    with monkeypatch.context() as busy:
        def fetch(*_args):
            raise base.ProviderError("Busy right now. We'll retry shortly.", "rate_limited", retryable=True, status=503)
        busy.setattr(type(eng.get_provider(linked.name)), "fetch", fetch)
        linked.push()
    row = linked.event(rid)
    assert (row["title"], row["sync_status"], row["sync_error"]) == ("Lab (mine)", "pending", "Busy right now. We'll retry shortly.")
    linked.push()
    assert (linked.event(rid)["sync_status"], linked.event(rid)["sync_error"], linked.title_there(rid)) == ("synced", None, "Lab (mine)")


def test_one_event_that_breaks_something_does_not_hold_up_the_others(linked, add_event, monkeypatch, caplog):
    titles = ("Before", "Broken", "After")
    ids = [add_event(linked.client.user_id, title, days_ahead(4, "15:00"), days_ahead(4, "16:00")) for title in titles]
    linked.sql("UPDATE events SET sync_status = 'pending' WHERE user_id = %s", linked.client.user_id)
    provider = type(eng.get_provider(linked.name))
    real = provider.push_create

    def push_create(self, conn, event):
        if event["title"] == "Broken":
            raise KeyError("a bug of ours, with details nobody should see")
        return real(self, conn, event)
    with monkeypatch.context() as bug:
        bug.setattr(provider, "push_create", push_create)
        linked.push()
    rows = [linked.sql.one("SELECT sync_status, sync_error FROM events WHERE id = %s", i) for i in ids]
    assert [r["sync_status"] for r in rows] == ["synced", "error", "synced"] and "a bug of ours" in caplog.text
    assert rows[1]["sync_error"] == "Something unexpected went wrong while syncing an event."
    history = linked.client.get("/api/calendar/sync-history").get_json()["history"][0]
    assert (history["status"], history["pushed"], history["error"]) == ("partial", 2, rows[1]["sync_error"])
    linked.push()                                               # tried again with the next sync
    assert sorted(linked.titles_there()) == sorted(titles)


def test_a_sync_that_breaks_is_recorded_and_deletes_nothing(linked, monkeypatch, caplog):
    rid = linked.seed("Lab")
    linked.sync()

    def pull(*_args):
        raise KeyError("a bug of ours")
    monkeypatch.setattr(type(eng.get_provider(linked.name)), "pull", pull)
    r = linked.client.post(f"/api/calendar/connections/{linked.cid}/sync")
    (result,) = r.get_json()["results"]
    assert r.status_code == 200 and (result["status"], result["error"]) == ("error", "Something unexpected went wrong while syncing.")
    assert linked.connection()["status"] == "error" and linked.event(rid)["is_deleted"] == 0 and "a bug of ours" in caplog.text


def test_an_event_deleted_before_it_was_ever_sent_is_not_sent(linked, add_event):
    mine = add_event(linked.client.user_id, "Oops", days_ahead(4, "15:00"), days_ahead(4, "16:00"))
    linked.sql("UPDATE events SET sync_status = 'pending', is_deleted = 1 WHERE id = %s", mine)
    linked.push()
    assert linked.titles_there() == [] and linked.sql.scalar("SELECT sync_status FROM events WHERE id = %s", mine) == "local"


def test_a_new_version_without_any_change_is_no_news(connect):
    """Google counts a changed colour or reminder as a new version."""
    linked = connect("google")
    rid = linked.seed("Lab")
    linked.sync()
    before = linked.event(rid)
    linked.edit_there(rid, "Lab")
    assert linked.sync()["pulled"] == 0
    after = linked.event(rid)
    assert after["etag"] != before["etag"] and after["sync_status"] == "synced"
    linked.rename(after["id"], "Lab 2")
    linked.push()
    assert linked.title_there(rid) == "Lab 2" and linked.event(rid)["conflict_note"] is None       # with the new version's etag


def test_only_the_calendar_for_new_events_gets_the_older_ones(connect, add_event):
    """"Sync now" also sends what was here before the calendar was connected."""
    linked = connect("google")
    add_event(linked.client.user_id, "From before", days_ahead(4, "15:00"), days_ahead(4, "16:00"))
    linked.client.post("/api/calendar/default-target", json={"connection_id": None})
    linked.sync("manual")
    assert linked.titles_there() == []
    linked.client.post(f"/api/calendar/connections/{linked.cid}", json={"is_default_target": True})
    linked.sync("auto")
    assert linked.titles_there() == []
    linked.sync("manual")
    assert linked.titles_there() == ["From before"]


# --------------------------------------------------------------------------- in the background
def test_a_failure_in_the_background_is_logged_and_the_next_edit_is_sent(connect, add_event, monkeypatch, caplog):
    linked = connect("google")
    monkeypatch.setenv("CALENDAR_SYNC_INLINE", "0")

    def broken(*_args, **_kw):
        raise RuntimeError("the database is restarting")
    with monkeypatch.context() as outage:
        outage.setattr(eng, "push_pending", broken)
        outage.setattr(eng, "sync_connection", broken)
        eng.schedule_push(linked.client.user_id)
        eng.sync_in_background(linked.client.user_id, [linked.cid])
        eng.wait_for_pending()
    assert "Background calendar push failed" in caplog.text and "Background calendar refresh failed" in caplog.text
    linked.client.post("/api/calendar/events/add", json={"title": "Lab", "start_time": days_ahead(3)[:10] + "T10:00",
                                                         "end_time": days_ahead(3)[:10] + "T11:00"})
    eng.wait_for_pending()
    assert linked.titles_there() == ["Lab"]


def test_opening_the_calendar_refreshes_it_at_most_once_a_minute(connect, monkeypatch):
    linked = connect("google")
    clock = [1000.0]
    monkeypatch.setattr(eng.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(eng, "_last_auto", {})

    def opened():
        linked.sql("UPDATE calendar_connections SET last_synced_at = now() AT TIME ZONE 'UTC' - interval '1 hour' WHERE id = %s", linked.cid)
        return linked.client.get("/api/calendar/connections").get_json()["refreshing"]
    seen = []
    for clock[0] in (1000.0, 1059.0, 1061.0):
        seen.append(opened())
    assert seen == [True, False, True] and list(eng._last_auto) == [linked.client.user_id]
    clock[0] = 2000.0
    assert linked.client.get("/api/calendar/connections").get_json()["refreshing"] is False      # it was refreshed just now

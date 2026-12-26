"""Adding and changing an event by hand: what is refused, what is corrected, and what a calendar page may ask for."""
import pytest

from support.calendar_fakes import vcal, vevent
from support.clock import days_ahead

FINE = {"title": "Lab", "start_time": "2030-01-05T10:00", "end_time": "2030-01-05T11:00"}


@pytest.fixture
def event(client):
    return client.post("/api/calendar/events/add", json=FINE).get_json()["event_id"]


@pytest.mark.parametrize("change, message", [
    ({"title": "  "}, "title cannot be empty"), ({"title": None, "start_time": None}, "Invalid date/time"), ({"title": "x" * 256}, "exceeds 255"),
    ({"end_time": "2030-01-05T10:00"}, "End time must be after"), ({"end_time": "2030-01-05T09:00"}, "End time must be after"),
    ({"start_time": "2030-01-05 10:00"}, "Invalid date/time"), ({"start_time": "2030-02-30T10:00"}, "Invalid date/time"), ({"end_time": ""}, "Invalid date/time"),
    ({"is_all_day": True, "start_time": "someday"}, "Invalid date/time"), ({"is_all_day": True, "end_time": "2030-13-01"}, "Invalid date/time"),
    ({"start_time": "1492-10-12T10:00"}, "Check the year"), ({"is_all_day": "1", "start_time": "2030-01-05", "end_time": "2300-01-01"}, "Check the year"),
])
def test_an_event_that_cannot_be_is_refused_and_nothing_changes(client, sql, event, change, message):
    for path in ("/api/calendar/events/add", f"/api/calendar/events/update/{event}"):
        r = client.post(path, json={**FINE, **change})
        assert (r.status_code, r.get_json()["code"]) == (400, "VALIDATION_ERROR") and message in r.get_json()["error"], path
    assert sql("SELECT title, start_time FROM events WHERE user_id = %s", client.user_id) == [{"title": "Lab", "start_time": "2030-01-05 10:00:00"}]


@pytest.mark.parametrize("sent, start, end", [
    ({"start_time": "2030-01-05", "end_time": "2030-01-07"}, "2030-01-05", "2030-01-07"), ({"start_time": "2030-01-05", "end_time": ""}, "2030-01-05", "2030-01-06"),
    ({"start_time": "2030-01-05T10:00", "end_time": "2030-01-05T11:00"}, "2030-01-05", "2030-01-06"),
    ({"start_time": "2030-01-05", "end_time": "2030-01-01"}, "2030-01-05", "2030-01-06"),
])
def test_a_whole_day_lasts_at_least_until_the_next(client, sql, event, sent, start, end):
    assert client.post(f"/api/calendar/events/update/{event}", json={**FINE, **sent, "is_all_day": True}).status_code == 200
    assert sql.one("SELECT start_time, end_time, is_all_day FROM events WHERE id = %s", event) == {"start_time": start, "end_time": end, "is_all_day": 1}


@pytest.mark.parametrize("sent, start, end", [
    ({"start_time": "2030-01-05T21:00", "end_time": "2030-01-06T10:00"}, "2030-01-05 21:00:00", "2030-01-06 10:00:00"),
    ({"start_time": "2030-01-05T17:00", "end_time": "2030-01-07T20:00"}, "2030-01-05 17:00:00", "2030-01-07 20:00:00"),
])
def test_an_event_may_go_on_after_midnight(client, sql, event, sent, start, end):
    assert client.post(f"/api/calendar/events/update/{event}", json={**FINE, **sent}).status_code == 200
    assert sql.one("SELECT start_time, end_time FROM events WHERE id = %s", event) == {"start_time": start, "end_time": end}


def test_an_edit_leaves_alone_what_the_form_does_not_show(client, sql):
    """Regression: the calendar's form has no category, so every edit set it back to "General"."""
    lab = client.post("/api/calendar/events/add", json={**FINE, "category": "Class", "location": "Hall B", "description": "Bring goggles"}).get_json()["event_id"]
    assert client.post(f"/api/calendar/events/update/{lab}", json={**FINE, "title": "Lab 2"}).status_code == 200
    saved = sql.one("SELECT title, category, location, description FROM events WHERE id = %s", lab)
    assert saved == {"title": "Lab 2", "category": "Class", "location": "Hall B", "description": "Bring goggles"}
    client.post(f"/api/calendar/events/update/{lab}", json={**FINE, "location": "", "description": "", "category": "Lab"})      # emptied on purpose
    assert sql.one("SELECT category, location, description FROM events WHERE id = %s", lab) == {"category": "Lab", "location": "", "description": ""}


def test_an_event_can_belong_to_a_task_of_ones_own(client, seed, sql):
    task = seed.task(client.user_id, "Lab report")
    for name, value, status in (("task_id", task, 201), ("planner_task_id", str(task), 201), ("task_id", "", 201), ("task_id", "abc", 400), ("task_id", 999_999_999, 404)):
        assert client.post("/api/calendar/events/add", json={**FINE, name: value}).status_code == status, value
    linked = [r["planner_task_id"] for r in sql("SELECT planner_task_id FROM events WHERE user_id = %s ORDER BY id", client.user_id)]
    assert linked == [task, task, None]


def test_an_event_that_is_gone_cannot_be_changed_or_deleted_again(client, event):
    assert client.post(f"/api/calendar/events/delete/{event}").status_code == 200
    for path in (f"/api/calendar/events/delete/{event}", f"/api/calendar/events/update/{event}", "/api/calendar/events/update/999999999"):
        r = client.post(path, json=FINE)
        assert (r.status_code, r.get_json()["code"]) == (404, "EVENT_NOT_FOUND"), path
    assert client.post(f"/api/calendar/events/{event}/dismiss-conflict").get_json() == {"dismissed": False}


def test_a_deleted_event_can_be_taken_back(client, make_client, event, sql):
    assert client.post(f"/api/calendar/events/restore/{event}").get_json()["code"] == "NOTHING_TO_UNDO"                    # it is there
    client.post(f"/api/calendar/events/delete/{event}")
    assert make_client().post(f"/api/calendar/events/restore/{event}").status_code == 409                              # somebody else's
    assert client.post(f"/api/calendar/events/restore/{event}").status_code == 200
    assert sql.one("SELECT title, start_time, is_deleted, deleted_at, sync_status FROM events WHERE id = %s", event) == {
        "title": "Lab", "start_time": "2030-01-05 10:00:00", "is_deleted": 0, "deleted_at": None, "sync_status": "local"}
    assert client.post(f"/api/calendar/events/restore/{event}").status_code == 409


def test_an_event_of_an_imported_file_that_was_taken_back_is_not_doubled_by_the_next_import(client, sql):
    """It lost the mark by which the next import finds it."""
    begin, end = (days_ahead(4, clock).replace(" ", "T").translate({45: "", 58: ""}) + "Z" for clock in ("10:00", "11:00"))

    def imported():
        return client.post("/api/calendar/ics/import", json={"text": vcal(vevent("exam-1", "Exam", begin, end))}).get_json()["result"]
    assert imported()["created"] == 1
    exam = sql.scalar("SELECT id FROM events WHERE user_id = %s", client.user_id)
    client.post(f"/api/calendar/events/delete/{exam}")
    assert client.post(f"/api/calendar/events/restore/{exam}").status_code == 200
    assert imported()["created"] == 0
    assert sql("SELECT id, is_deleted FROM events WHERE user_id = %s", client.user_id) == [{"id": exam, "is_deleted": 0}]


def test_a_page_has_to_say_which_days_it_shows(client, event, seed):
    seed.task(client.user_id, "Essay", due_date="2030-01-05", due_time="soon")                      # an old row nobody can read
    for query in ("", "?start=2030-01-01", "?end=2030-01-31"):
        r = client.get("/api/calendar/feed" + query)
        assert (r.status_code, r.get_json()["code"]) == (400, "MISSING_RANGE")
    for start, end, found in (("2030-01-05T10:59:00Z", "2030-01-06T00:00:00Z", 2), ("2030-01-05T11:00:00Z", "2030-01-06T00:00:00Z", 1),
                              ("2030-01-05T05:00:00-05:30", "2030-01-05T05:31:00-05:30", 2), ("2030-01-05", "2030-01-06", 2),
                              ("2030-01-06", "2030-01-07", 0), ("soon", "later", 0)):
        feed = client.get("/api/calendar/feed", query_string={"start": start, "end": end}).get_json()["feed"]
        assert len(feed) == found, (start, end)                   # the event from 10 to 11, and the essay: a time nobody can read is any time that day


def test_a_study_block_does_not_hide_the_deadline_it_is_for(client, seed):
    """Regression: as soon as time was planned for a task, its deadline was gone from the calendar."""
    essay = seed.task(client.user_id, "Essay", due_date="2030-01-05")
    for source in ("calendar", "ai", "syllabix"):
        seed.event(client.user_id, "Study: Essay", "2030-01-05 10:00:00", "2030-01-05 11:00:00", planner_task_id=essay, source=source)
    feed = client.get("/api/calendar/feed?start=2030-01-05&end=2030-01-07").get_json()["feed"]
    assert sorted((e["entity_type"], e["title"]) for e in feed) == [("event", "Study: Essay")] * 3 + [("task", "Essay")]


def test_a_task_that_is_an_event_from_google_is_shown_once(client, seed):
    """Such tasks were made until migration 0012. The ones that somebody has worked with are still there."""
    lab = seed.task(client.user_id, "Lab", due_date="2030-01-05", due_time="10:00", subject="Google Calendar")
    seed.event(client.user_id, "Lab", "2030-01-05 10:00:00", "2030-01-05 11:00:00", planner_task_id=lab, source="google")
    assert [e["entity_type"] for e in client.get("/api/calendar/feed?start=2030-01-05&end=2030-01-06").get_json()["feed"]] == ["event"]


@pytest.mark.parametrize("due_time, start, end, whole_day", [
    (None, "2030-01-05", "2030-01-06", 1), ("23:59", "2030-01-05", "2030-01-06", 1),
    ("17:00", "2030-01-05T16:30:00Z", "2030-01-05T17:00:00Z", 0), ("23:58", "2030-01-05T23:28:00Z", "2030-01-05T23:58:00Z", 0),
    ("00:10", "2030-01-05T00:00:00Z", "2030-01-05T00:10:00Z", 0), ("00:00", "2030-01-05T00:00:00Z", "2030-01-05T00:30:00Z", 0),
])
def test_a_deadline_is_only_on_the_day_it_is_due(client, seed, due_time, start, end, whole_day):
    """Regression: a task due at 11:59 PM, the default, was drawn for as long as its work takes, so it was on the next day as well."""
    seed.task(client.user_id, "Bio lab report", due_date="2030-01-05", due_time=due_time, estimated_minutes=300)
    (task,) = client.get("/api/calendar/feed?start=2030-01-04&end=2030-01-08").get_json()["feed"]
    assert (task["start_time"], task["end_time"], task["is_all_day"]) == (start, end, whole_day)
    for day, found in (("04", 0), ("05", 1), ("06", 0)):
        assert len(client.get(f"/api/calendar/feed?start=2030-01-{day}&end=2030-01-0{int(day) + 1}").get_json()["feed"]) == found, day


@pytest.mark.parametrize("blocks, code", [
    ([], "EMPTY_SCHEDULE"), (None, "EMPTY_SCHEDULE"), ("monday", "VALIDATION_ERROR"), (["monday"], "VALIDATION_ERROR"), ([{}] * 51, "VALIDATION_ERROR"),
    ([{"date": "2030-01-05", "start_time": "10:00", "end_time": "09:00"}], "VALIDATION_ERROR"), ([{"date": "2030-02-30", "start_time": "10:00", "end_time": "11:00"}], "VALIDATION_ERROR"),
    ([{"date": "2030-01-05", "start_time": "10:00", "end_time": "11:00"}, {"date": "2030-01-05", "start_time": "10:30", "end_time": "11:30"}], "VALIDATION_ERROR"),
])
def test_a_proposed_schedule_is_all_or_nothing(client, sql, blocks, code):
    r = client.post("/api/calendar/apply-schedule", json={"blocks": blocks})
    assert (r.status_code, r.get_json()["code"]) == (400, code)
    assert sql.scalar("SELECT COUNT(*) FROM events WHERE user_id = %s", client.user_id) == 0

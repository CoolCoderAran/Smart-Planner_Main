"""Adding and changing an event by hand: what is refused, what is corrected, and what a calendar page may ask for."""
import pytest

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


def test_a_page_has_to_say_which_days_it_shows(client, event, seed):
    seed.task(client.user_id, "Essay", due_date="2030-01-05", due_time="soon")                      # an old row nobody can read
    for query in ("", "?start=2030-01-01", "?end=2030-01-31"):
        r = client.get("/api/calendar/feed" + query)
        assert (r.status_code, r.get_json()["code"]) == (400, "MISSING_RANGE")
    for start, end, found in (("2030-01-05T10:59:00Z", "2030-01-06T00:00:00Z", 1), ("2030-01-05T11:00:00Z", "2030-01-06T00:00:00Z", 0),
                              ("2030-01-05T05:00:00-05:30", "2030-01-05T05:31:00-05:30", 1), ("2030-01-05", "2030-01-06", 1), ("soon", "later", 0)):
        feed = client.get("/api/calendar/feed", query_string={"start": start, "end": end}).get_json()["feed"]
        assert len(feed) == found, (start, end)


def test_a_task_with_a_study_block_is_not_shown_twice(client, seed):
    essay, _lab = seed.task(client.user_id, "Essay", due_date="2030-01-05"), seed.task(client.user_id, "Lab report", due_date="2030-01-05")
    client.post("/api/calendar/events/add", json={**FINE, "title": "Study: Essay", "task_id": essay})
    feed = client.get("/api/calendar/feed?start=2030-01-05&end=2030-01-07").get_json()["feed"]
    assert sorted((e["entity_type"], e["title"]) for e in feed) == [("event", "Study: Essay"), ("task", "Lab report")]


@pytest.mark.parametrize("blocks, code", [
    ([], "EMPTY_SCHEDULE"), (None, "EMPTY_SCHEDULE"), ("monday", "VALIDATION_ERROR"), (["monday"], "VALIDATION_ERROR"), ([{}] * 51, "VALIDATION_ERROR"),
    ([{"date": "2030-01-05", "start_time": "10:00", "end_time": "09:00"}], "VALIDATION_ERROR"), ([{"date": "2030-02-30", "start_time": "10:00", "end_time": "11:00"}], "VALIDATION_ERROR"),
    ([{"date": "2030-01-05", "start_time": "10:00", "end_time": "11:00"}, {"date": "2030-01-05", "start_time": "10:30", "end_time": "11:30"}], "VALIDATION_ERROR"),
])
def test_a_proposed_schedule_is_all_or_nothing(client, sql, blocks, code):
    r = client.post("/api/calendar/apply-schedule", json={"blocks": blocks})
    assert (r.status_code, r.get_json()["code"]) == (400, code)
    assert sql.scalar("SELECT COUNT(*) FROM events WHERE user_id = %s", client.user_id) == 0

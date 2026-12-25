"""Students live in every time zone. The night the clocks are set forward has an hour that doesn't exist, the night they
are set back has one twice, some offsets are no whole hours, "today" is two different days around the world, and browsers
still report names that were given up long ago."""
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

RENAMED = {"Asia/Calcutta": "Asia/Kolkata", "Asia/Katmandu": "Asia/Kathmandu", "Asia/Saigon": "Asia/Ho_Chi_Minh", "Asia/Rangoon": "Asia/Yangon",
           "America/Buenos_Aires": "America/Argentina/Buenos_Aires", "America/Indianapolis": "America/Indiana/Indianapolis",
           "Europe/Kiev": "Europe/Kyiv", "Atlantic/Faeroe": "Atlantic/Faroe", "US/Eastern": "America/New_York"}


def add(client, start, end, **more):
    return client.post("/api/calendar/events/add", json={"title": "Lab", "start_time": start, "end_time": end, **more})


@pytest.fixture
def stored(sql):
    """``stored(client)`` -> the times of this student's events as they are in the database (UTC)."""
    return lambda client: [(r["start_time"], r["end_time"]) for r in
                           sql("SELECT start_time, end_time FROM events WHERE user_id = %s ORDER BY id", client.user_id)]


# --------------------------------------------------------------------------- old names
@pytest.mark.parametrize("old, new", RENAMED.items())
def test_an_old_name_means_the_same_place(make_client, stored, old, new):
    """Chrome says Asia/Calcutta to this day."""
    here, there = make_client("UTC"), make_client(new)
    saved = here.post("/api/settings", json={"changes": {"timezone": old}})
    assert saved.status_code == 200 and saved.get_json()["settings"]["timezone"] == old
    answers = []
    for client in (here, there):
        for month in ("01", "07"):                                       # winter and summer
            assert add(client, f"2030-{month}-05T09:30", f"2030-{month}-05T11:00").status_code == 201
        client.post("/planner/add", json={"title": "Essay", "due_date": "2030-07-05", "due_time": "17:00"})
        feed = client.get("/api/calendar/feed?start=2030-01-01T00:00:00Z&end=2030-12-31T00:00:00Z").get_json()["feed"]
        days = [day["date"] for day in client.get("/planner/view").get_json()["days"]]
        answers.append((stored(client), sorted((e["title"], e["start_time"], e["end_time"]) for e in feed), days))
    assert answers[0] == answers[1] and len(answers[0][1]) == 3


def test_signing_up_with_an_old_name_or_one_that_does_not_exist(anon, sql):
    for name, kept in (("Asia/Calcutta", "Asia/Calcutta"), ("Mars/Olympus_Mons", "UTC"), ("", "UTC")):
        browser = anon.application.test_client()
        browser.get("/signup")
        with browser.session_transaction() as s:
            token = s["csrf_token"]
        address = f"zone{abs(hash(name))}@syllabix.test"
        r = browser.post("/signup", data={"csrf_token": token, "email": address, "password": "Str0ng-Passw0rd!", "timezone": name},
                         environ_base={"REMOTE_ADDR": f"198.51.100.{len(name)}"})
        assert r.status_code == 302 and sql.scalar("SELECT timezone FROM users WHERE email = %s", address) == kept


# --------------------------------------------------------------------------- the clocks change
def test_the_night_the_clocks_are_set_forward(make_client, stored):
    """New York, 14 March 2027: after 1:59 AM comes 3:00 AM."""
    c = make_client("America/New_York")
    assert add(c, "2027-03-14T01:00", "2027-03-14T04:00").status_code == 201
    assert stored(c) == [("2027-03-14 06:00:00", "2027-03-14 08:00:00")]                         # two hours, not three
    r = add(c, "2027-03-14T02:30", "2027-03-14T03:15")                                          # begins at what is 3:30 then
    assert r.status_code == 400 and "End time must be after start time" in r.get_json()["error"] and "clocks" in r.get_json()["error"]
    block = {"title": "Read", "date": "2027-03-14", "start_time": "02:30", "end_time": "03:15"}
    r = c.post("/api/calendar/apply-schedule", json={"blocks": [block]})
    assert r.status_code == 400 and "clocks" in r.get_json()["error"] and len(stored(c)) == 1
    assert add(c, "2027-03-14T02:30", "2027-03-14T04:15").status_code == 201
    assert stored(c)[1] == ("2027-03-14 07:30:00", "2027-03-14 08:15:00")


def test_the_night_the_clocks_are_set_back(make_client, stored):
    """New York, 7 November 2027: 1:00 to 1:59 AM happens twice. The first one counts."""
    c = make_client("America/New_York")
    assert add(c, "2027-11-07T01:30", "2027-11-07T01:45").status_code == add(c, "2027-11-07T01:30", "2027-11-07T02:30").status_code == 201
    assert stored(c) == [("2027-11-07 05:30:00", "2027-11-07 05:45:00"), ("2027-11-07 05:30:00", "2027-11-07 07:30:00")]


@pytest.mark.parametrize("zone, start, utc", [
    ("Asia/Kathmandu", "2030-01-05T09:00", "2030-01-05 03:15:00"), ("Asia/Kolkata", "2030-01-05T00:15", "2030-01-04 18:45:00"),
    ("Pacific/Chatham", "2030-01-05T09:00", "2030-01-04 19:15:00"), ("Pacific/Chatham", "2030-07-05T09:00", "2030-07-04 20:15:00"),
    ("Australia/Lord_Howe", "2030-01-05T09:00", "2030-01-04 22:00:00"), ("Australia/Lord_Howe", "2030-07-05T09:00", "2030-07-04 22:30:00"),
    ("Pacific/Kiritimati", "2030-01-01T00:30", "2029-12-31 10:30:00"), ("Pacific/Pago_Pago", "2029-12-31T23:30", "2030-01-01 10:30:00"),
])
def test_offsets_that_are_no_whole_hours_or_reach_into_another_year(make_client, stored, zone, start, utc):
    c = make_client(zone)
    assert add(c, start, start[:11] + "23:59").status_code == 201 and stored(c)[0][0] == utc
    feed = c.get("/api/calendar/feed?start=2029-12-01T00:00:00Z&end=2030-12-31T00:00:00Z").get_json()["feed"]
    assert datetime.fromisoformat(feed[0]["start_time"]).astimezone(ZoneInfo(zone)).strftime("%Y-%m-%dT%H:%M") == start


# --------------------------------------------------------------------------- today
@pytest.mark.parametrize("zone", ["Pacific/Kiritimati", "Asia/Calcutta", "UTC", "America/New_York", "Pacific/Pago_Pago"])
def test_today_is_the_students_own_day(make_client, zone):
    """On Kiritimati it is always at least one day later than on Pago Pago."""
    c, here = make_client(zone), ZoneInfo(zone)
    before = datetime.now(here).date().isoformat()
    parsed = c.post("/planner/parse", json={"text": "Essay today"}).get_json()["parsed"]["due_date"]
    typed = c.post("/planner/quick-add", json={"title": "Essay", "recurrence": "daily"}).get_json()["task"]["due_date"]
    first = c.get("/planner/view").get_json()["days"][0]
    after = datetime.now(here).date().isoformat()                         # (in case midnight passes right now)
    assert before <= parsed <= typed <= first["date"] <= after and first["label"] == "Today"


def test_a_deadline_at_midnight_is_on_the_students_day(make_client):
    """11:59 PM on Pago Pago is already the day after tomorrow on Kiritimati."""
    c = make_client("Pacific/Pago_Pago")
    for title, due_time in (("Essay", "23:59"), ("Quiz", "23:58")):
        c.post("/planner/add", json={"title": title, "due_date": "2030-01-05", "due_time": due_time, "estimated_minutes": 90})
    tasks = {t["title"]: t for t in c.get("/api/calendar/feed?start=2030-01-06T10:00:00Z&end=2030-01-06T10:59:00Z").get_json()["feed"]}
    assert (tasks["Essay"]["is_all_day"], tasks["Essay"]["start_time"], tasks["Essay"]["end_time"]) == (1, "2030-01-05", "2030-01-06")
    assert (tasks["Quiz"]["is_all_day"], tasks["Quiz"]["start_time"], tasks["Quiz"]["end_time"]) == (0, "2030-01-06T10:28:00Z", "2030-01-06T10:58:00Z")
    assert c.get("/api/calendar/feed?start=2030-01-06T11:00:00Z&end=2030-01-07T11:00:00Z").get_json()["feed"] == []       # the next day there

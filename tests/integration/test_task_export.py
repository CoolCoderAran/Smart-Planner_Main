"""Tasks to take along: one clean table as CSV or JSON, and an .ics file that every calendar can read (checked against the
rules of RFC 5545 that importers stumble over)."""
import csv
import io
import re
from datetime import date, datetime, timedelta, timezone

import icalendar
import pytest

NEW_YORK = "America/New_York"


@pytest.fixture
def student(make_client, seed, sql, make_user):
    """A project with two steps, one of them done, another task that waits for it, and what doesn't belong into an export."""
    c = make_client(NEW_YORK)
    c.project = seed.task(c.user_id, "Projet « Été » 🌞", subject="Français", priority=1, due_date="2030-07-01", due_time="17:30",
                          estimated_minutes=90, notes="First line\nsecond; with, signs", created_at="2030-01-02 03:04:05")
    c.step = seed.task(c.user_id, "Step", parent_id=c.project)
    c.done = seed.task(c.user_id, "Done step", parent_id=c.project, completed=1, completed_at="2030-06-01 02:30:00")
    c.talk = seed.task(c.user_id, "Talk", due_date="2030-12-24", due_time="23:59", recurrence="weekly:mon,wed")
    for needed in c.project, c.step:
        sql.insert("task_dependencies", returning="task_id", user_id=c.user_id, task_id=c.talk, depends_on_task_id=needed)
    seed.task(c.user_id, "Thrown away", is_deleted=1, due_date="2030-01-01")
    seed.task(make_user(), "Somebody else’s", due_date="2030-01-01")
    return c


# --------------------------------------------------------------------------- CSV and JSON
def test_the_csv_is_one_table_with_a_row_for_every_task(student):
    r = student.raw.get("/planner/export?format=csv")
    assert r.status_code == 200 and r.headers["Content-Type"] == "text/csv; charset=utf-8"
    assert re.fullmatch(r"attachment; filename=syllabix-tasks-\d{8}\.csv", r.headers["Content-Disposition"])
    assert r.data.startswith(b"\xef\xbb\xbf")                                   # or Excel shows "Ã‰tÃ©"
    rows = list(csv.DictReader(io.StringIO(r.data.decode("utf-8-sig"))))
    assert [row["title"] for row in rows] == ["Projet « Été » 🌞", "Step", "Done step", "Talk"]             # steps follow their project
    assert rows[0] == {
        "title": "Projet « Été » 🌞", "course": "Français", "priority": "1", "due_date": "2030-07-01", "due_time": "17:30",
        "estimated_minutes": "90", "status": "open", "completed_at": "", "part_of": "", "waits_for": "", "repeats": "",
        "notes": "First line\nsecond; with, signs", "created_at": "2030-01-01 22:04", "id": str(student.project), "part_of_id": ""}
    assert (rows[2]["status"], rows[2]["completed_at"], rows[2]["part_of"]) == ("done", "2030-05-31 22:30", "Projet « Été » 🌞")
    assert (rows[3]["waits_for"], rows[3]["repeats"]) == ("Projet « Été » 🌞; Step", "weekly:mon,wed")
    assert student.raw.get("/planner/export").data == r.data                    # CSV is what you get if you don't say


def test_the_csv_neutralises_spreadsheet_formulas(client, seed):
    seed.task(client.user_id, "=HYPERLINK(\"http://evil\")", notes="+cmd|' /C calc'!A0", subject="@SUM(1)")
    row = next(csv.DictReader(io.StringIO(client.raw.get("/planner/export").data.decode("utf-8-sig"))))
    assert (row["title"], row["notes"], row["course"]) == ("'=HYPERLINK(\"http://evil\")", "'+cmd|' /C calc'!A0", "'@SUM(1)")


def test_the_json_has_the_same_rows_with_lists_and_numbers(student):
    r = student.raw.get("/planner/export?format=JSON")
    assert r.headers["Content-Type"] == "application/json; charset=utf-8" and r.headers["Content-Disposition"].endswith(".json")
    data = r.get_json()
    assert set(data) == {"exported_at", "timezone", "tasks"} and data["timezone"] == NEW_YORK
    assert "Projet « Été » 🌞" in r.data.decode()                               # readable, not \\u00c9
    assert [t["id"] for t in data["tasks"]] == [student.project, student.step, student.done, student.talk]
    assert data["tasks"][0]["priority"] == 1 and data["tasks"][3]["waits_for"] == ["Projet « Été » 🌞", "Step"]
    assert data["tasks"][1]["part_of_id"] == student.project and data["tasks"][1]["due_date"] is None


def test_an_empty_list_and_an_unknown_format(client):
    assert client.raw.get("/planner/export").data.decode("utf-8-sig").splitlines() == [
        "title,course,priority,due_date,due_time,estimated_minutes,status,completed_at,part_of,waits_for,repeats,notes,created_at,id,part_of_id"]
    assert client.raw.get("/planner/export?format=json").get_json()["tasks"] == []
    r = client.get("/planner/export?format=xlsx")
    assert (r.status_code, r.get_json()["code"]) == (400, "INVALID_FORMAT")


# --------------------------------------------------------------------------- .ics
def read_ics(client, url="/calendar/export.ics"):
    """The file as a calendar, after checking what RFC 5545 asks of every such file. Returns ``{uid: event}``."""
    r = client.raw.get(url)
    assert r.status_code == 200 and r.headers["Content-Type"].startswith("text/calendar")
    text = r.data.decode("utf-8")
    assert text.endswith("\r\n") and not re.search(r"(?<!\r)\n|\r(?!\n)", text)                                # 3.1: lines end with CR LF
    assert max(len(line.encode()) for line in text.split("\r\n")) <= 75                                         # ...and are folded at 75 octets
    assert not re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", text)                                             # 3.3.11: no control characters
    lines = text.replace("\r\n ", "").split("\r\n")
    assert lines[0] == "BEGIN:VCALENDAR" and lines[-2:] == ["END:VCALENDAR", ""]
    assert [sum(line.startswith(name) for line in lines) for name in ("VERSION:2.0", "PRODID:", "METHOD:")] == [1, 1, 1]
    calendar = icalendar.Calendar.from_ical(r.data)
    assert calendar.subcomponents and not calendar.errors                                                       # 3.6: at least one component
    events = calendar.walk("VEVENT")
    for event in events:
        assert not event.errors and all(len(event.get(name) if isinstance(event.get(name), list) else [event[name]]) == 1
                                        for name in ("UID", "DTSTAMP", "DTSTART", "SUMMARY"))                    # 3.6.1
        start, end = event["DTSTART"].dt, event["DTEND"].dt
        assert end > start and type(end) is type(start) and (not isinstance(start, datetime) or start.utcoffset() == timedelta(0))
    by_uid = {str(event["UID"]): event for event in events}
    assert len(by_uid) == len(events)                                                                           # 3.8.4.7: unique
    return by_uid


def test_the_ics_file_has_events_study_blocks_and_open_deadlines(student, seed, sql):
    soon = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=2)
    span = f"{soon:%Y-%m-%d %H:%M:%S}", f"{soon + timedelta(minutes=50):%Y-%m-%d %H:%M:%S}"
    lecture = seed.event(student.user_id, "Lecture\x07 " + "ü" * 120, *span, location="Hall, 1; left", description="a\nb")
    study = seed.event(student.user_id, "Study: Step", *span, source="ai", planner_task_id=student.step)
    sql("UPDATE planner_tasks SET due_date = '2030-06-30' WHERE id = %s", student.done)
    events = read_ics(student)
    assert set(events) == {f"sp-{lecture}@smartplanner", f"sp-{study}@smartplanner", f"sp-task-{student.project}@smartplanner",
                           f"sp-task-{student.talk}@smartplanner"}               # nothing done, deleted or without a date
    assert str(events[f"sp-{lecture}@smartplanner"]["SUMMARY"]) == "Lecture " + "ü" * 120
    assert str(events[f"sp-{lecture}@smartplanner"]["LOCATION"]) == "Hall, 1; left"
    assert events[f"sp-{study}@smartplanner"]["DTSTART"].dt == soon and "TRANSP" not in events[f"sp-{study}@smartplanner"]


def test_a_deadline_in_the_ics_file(student):
    events = read_ics(student)
    timed, whole_day = events[f"sp-task-{student.project}@smartplanner"], events[f"sp-task-{student.talk}@smartplanner"]
    assert str(timed["SUMMARY"]) == "Due: Projet « Été » 🌞"
    assert timed["DTEND"].dt == datetime(2030, 7, 1, 21, 30, tzinfo=timezone.utc)                               # 5:30 PM in New York, in summer
    assert timed["DTEND"].dt - timed["DTSTART"].dt == timedelta(minutes=15)
    assert str(timed["DESCRIPTION"]) == "P1 · about 90 min\nFirst line\nsecond; with, signs" and timed["CATEGORIES"].to_ical().decode() == "Français"
    assert (whole_day["DTSTART"].dt, whole_day["DTEND"].dt) == (date(2030, 12, 24), date(2030, 12, 25))          # due at any time that day
    assert {str(e["TRANSP"]) for e in (timed, whole_day)} == {"TRANSPARENT"}                                    # it doesn't make anybody busy


def test_samples_and_dates_that_nobody_can_read_are_left_out(client, seed):
    seed.task(client.user_id, "Sample", due_date="2030-01-01", is_sample=True)
    for stored in "soon", "0202-12-23", "9999-12-31":
        seed.task(client.user_id, stored, due_date=stored)
    late = seed.task(client.user_id, "Odd time", due_date="2030-01-01", due_time="late")
    assert set(read_ics(client)) == {f"sp-task-{late}@smartplanner"}


def test_an_empty_calendar_is_a_valid_file_too(client):
    assert read_ics(client) == {}


def test_the_link_that_other_calendars_follow_has_no_deadlines(student):
    """They would double what a connected calendar already shows; only the file that is downloaded by hand has them."""
    url = student.post("/api/calendar/subscription/enable").get_json()["url"]
    assert read_ics(student, url[url.index("/calendar/"):]) == {}


def test_a_deadline_that_moves_replaces_the_old_one_when_the_file_is_imported_again(student):
    uid = f"sp-task-{student.project}@smartplanner"
    before = read_ics(student)[uid]
    student.post(f"/planner/update/{student.project}", json={"title": "Projet", "due_date": "2030-08-01", "due_time": "17:30"})
    after = read_ics(student)[uid]
    assert after["DTEND"].dt > before["DTEND"].dt and int(after["SEQUENCE"]) >= int(before["SEQUENCE"])

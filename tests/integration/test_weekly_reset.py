"""The Weekly Reset over HTTP: what it counts, moving and archiving with undo, the card on the dashboard, and the archive."""
import re
from datetime import date, datetime, timedelta, timezone
from html import unescape
from zoneinfo import ZoneInfo

import pytest

import weekly_reset
from support.clock import noon_zone

NY = ZoneInfo("America/New_York")
NOW = datetime(2027, 3, 17, 12, 0, tzinfo=NY)       # a Wednesday; the clocks went forward on Sunday, March 14
BLAME = re.compile(r"\b(overdue|late|missed|failed|behind|broken?|lost|only|streak)\b", re.I)


@pytest.fixture
def student(make_client, monkeypatch):
    """Somebody in New York, on Wednesday, March 17, 2027. Their last week is March 7 to 13."""
    monkeypatch.setattr(weekly_reset, "_now", lambda _conn, _user_id: (NOW, "sunday", False))
    return make_client("America/New_York")


def utc(month, day, hour, minute=0):
    return datetime(2027, month, day, hour, minute, tzinfo=NY).astimezone(timezone.utc).replace(tzinfo=None)


def text_of(client):
    r = client.raw.get("/weekly-reset")
    assert r.status_code == 200
    main = r.get_data(as_text=True).split('<main class="rs"')[1].split("</main>")[0]
    return " ".join(unescape(re.sub(r"<[^>]+>", " ", main)).split())


def due(sql, *ids):
    return [sql.scalar("SELECT due_date FROM planner_tasks WHERE id = %s", i) for i in ids]


def act(client, **body):
    r = client.post("/weekly-reset", json=body)
    assert r.status_code == 200, r.get_data(as_text=True)
    return r.get_json()


# --------------------------------------------------------------------------- looking back
def test_it_counts_the_week_that_is_over_on_the_students_own_days(student, seed):
    uid = student.user_id
    seed.task(uid, "First minute", completed=1, completed_at=utc(3, 7, 0, 0))
    seed.task(uid, "Last minute", completed=1, completed_at=utc(3, 13, 23, 59), priority=1)
    essay = seed.task(uid, "Essay", completed=1, completed_at=utc(3, 9, 15))
    seed.task(uid, "Outline", parent_id=essay, completed=1, completed_at=utc(3, 9, 14))
    seed.task(uid, "Week before", completed=1, completed_at=utc(3, 6, 23, 59))
    seed.task(uid, "This week", completed=1, completed_at=utc(3, 14, 0, 0))
    seed.task(uid, "Sample", completed=1, completed_at=utc(3, 9, 12), is_sample=True)
    seed.task(uid, "Thrown away", completed=1, completed_at=utc(3, 9, 12), is_deleted=1)
    for when, minutes, more in ((utc(3, 9, 12), 50, {}), (utc(3, 9, 23, 30), 25, {}), (utc(3, 10, 12), 30, {}), (utc(3, 6, 12), 45, {}), (utc(3, 14, 1), 60, {}),
                                (utc(3, 11, 12), 500, {"is_sample": True}), (utc(3, 11, 12), 0, {"status": "abandoned"})):
        seed.focus_session(uid, **{"status": "completed", "completed_at": when, "started_at": when, "duration_minutes": minutes, **more})
    text = text_of(student)
    assert "Done 3 tasks and 1 step of bigger ones" in text and "Focus 1 h 45 min 60 min more than the week before" in text
    assert "Days you studied 4 of 7" in text and "A good rhythm." in text
    assert "Tue Tuesday: 75 minutes of focus" in text and "Sat Saturday: something done" in text and "Mon Monday Tue" in text
    assert re.search(r"Last minute .*Essay .*First minute", text) and "Week before" not in text and "Sample" not in text and "Outline" not in text
    assert "Nothing left over" in text and not BLAME.search(text)


def test_less_than_the_week_before_is_not_worth_a_word(student, seed):
    for day, minutes in ((3, 300), (9, 20)):
        seed.focus_session(student.user_id, status="completed", completed_at=utc(3, day, 12), started_at=utc(3, day, 12), duration_minutes=minutes)
    text = text_of(student)
    assert "Focus 20 min Days" in text and "week before" not in text and "Every bit counts." in text


def test_a_quiet_week_is_a_quiet_week(student, seed):
    text = text_of(student)
    assert "A quiet week. This one starts fresh." in text and "Done 0 tasks" in text and "Focus 0 min" in text and not BLAME.search(text)
    seed.task(student.user_id, "Essay", due_date="2027-03-09")
    assert "A quiet week. Those are fine too." in text_of(student)


def test_long_lists_are_cut_and_the_rhythm_is_the_one_of_the_analytics_page(student, seed):
    for i in range(8):
        seed.task(student.user_id, f"Task {i}", completed=1, completed_at=utc(3, 10, 12, i))
    for day in (13, 14, 15, 17):                    # one day off doesn't end it
        seed.focus_session(student.user_id, status="completed", completed_at=utc(3, day, 11), started_at=utc(3, day, 10), duration_minutes=25)
    text = text_of(student)
    assert "and 2 more" in text and "4 days in your current rhythm" in text


# --------------------------------------------------------------------------- what is still open
@pytest.fixture
def open_tasks(student, seed):
    uid = student.user_id
    ids = {
        "thu": seed.task(uid, "Lab report", subject="Chem", due_date="2027-03-11", due_time="17:00"),
        "tue": seed.task(uid, "Problem set", due_date="2027-03-09", due_time="23:59"),
        "daily": seed.task(uid, "Vocabulary", due_date="2027-02-01", due_time="20:00", recurrence="daily"),
        "monday": seed.task(uid, "This Monday", due_date="2027-03-15"), "none": seed.task(uid, "Someday"),
        "ahead": seed.task(uid, "Talk", due_date="2027-03-20")}
    seed.task(uid, "Sample", due_date="2027-03-09", is_sample=True)
    seed.task(uid, "Unreadable", due_date="0207-03-09")
    return ids


def test_it_lists_what_was_due_before_this_week_with_its_new_day(student, open_tasks):
    text = text_of(student)
    assert "Still open: 3 tasks" in text and not BLAME.search(text.replace("Vocabulary", ""))
    assert "Lab report Chem · was due Thursday Move to tomorrow, 5:00 PM : Lab report Archive Lab report" in text
    assert "Problem set was due Mar 9 Move to Tuesday : Problem set" in text and "Vocabulary was due Feb 1 Move to today, 8:00 PM" in text
    assert not any(title in text for title in ("This Monday", "Someday", "Talk", "Sample", "Unreadable"))


def test_one_click_moves_everything_and_one_click_takes_it_back(student, open_tasks, sql):
    late = [open_tasks[k] for k in ("thu", "tue", "daily")]
    before = due(sql, *open_tasks.values())
    done = act(student, move="all")
    assert (done["summary"], done["left"]) == ("Moved 3 tasks to the days ahead", 0)
    assert due(sql, *late) == ["2027-03-18", "2027-03-23", "2027-03-17"] and due(sql, open_tasks["monday"]) == ["2027-03-15"]
    assert sql.scalar("SELECT due_time FROM planner_tasks WHERE id = %s", late[0]) == "17:00"
    r = student.post(f"/api/intelligence/revisions/{done['revision_id']}/undo", json={})
    assert r.status_code == 200 and due(sql, *open_tasks.values()) == before
    history = student.get("/api/intelligence/revisions").get_json()["revisions"][0]
    assert (history["kind"], history["summary"], history["status"]) == ("weekly_reset", "Moved 3 tasks to the days ahead", "undone")


def test_late_steps_go_along_but_not_beyond_their_task(student, seed, sql):
    uid = student.user_id
    top = seed.task(uid, "Project", due_date="2027-03-11", due_time="17:00")                    # -> Thursday, 18
    before = seed.task(uid, "Sources", parent_id=top, due_date="2027-03-10", due_time="18:00")     # Wednesday -> today
    after = seed.task(uid, "Slides", parent_id=top, due_date="2027-03-12")                      # Friday -> not after the project
    deep = seed.task(uid, "Pictures", parent_id=after, due_date="2027-03-13")
    done = seed.task(uid, "Topic", parent_id=top, due_date="2027-03-08", completed=1)
    free, ahead = seed.task(uid, "Rehearse", parent_id=top), seed.task(uid, "Print", parent_id=top, due_date="2027-03-19")
    odd = seed.task(uid, "Odd", parent_id=top, due_date="0207-03-10")
    assert act(student, move=[top])["summary"] == "Moved 1 task to the days ahead"
    assert due(sql, top, before, after, deep, done, free, ahead, odd) == [
        "2027-03-18", "2027-03-17", "2027-03-18", "2027-03-18", "2027-03-08", None, "2027-03-19", "0207-03-10"]


def test_archiving_takes_the_steps_and_the_study_blocks_along_and_undo_brings_them_back(student, open_tasks, seed, sql):
    uid, task = student.user_id, open_tasks["thu"]
    step, gone = seed.task(uid, "Step", parent_id=task), seed.task(uid, "Deleted before", parent_id=task, is_deleted=1)
    block = seed.event(uid, "Study: Lab report", "2027-03-18 20:00:00", "2027-03-18 21:00:00", source="ai", planner_task_id=step)
    past = seed.event(uid, "Study: Lab report", "2027-03-10 20:00:00", "2027-03-10 21:00:00", source="ai", planner_task_id=task)

    def live():
        return ([sql.scalar("SELECT is_deleted FROM planner_tasks WHERE id = %s", i) for i in (task, step, gone)],
                [sql.scalar("SELECT is_deleted FROM events WHERE id = %s", i) for i in (block, past)])
    done = act(student, archive=[task])
    assert (done["summary"], done["left"]) == ("Archived 1 task", 2) and live() == ([1, 1, 1], [1, 0])
    assert "Lab report" not in {t["title"] for t in student.get("/planner/view").get_json()["tasks"]}
    assert student.post(f"/api/intelligence/revisions/{done['revision_id']}/undo", json={}).status_code == 200
    assert live() == ([0, 0, 1], [0, 0])
    assert sql.scalar("SELECT count(*) FROM planner_tasks WHERE user_id = %s AND archived_at IS NOT NULL", uid) == 0


def test_only_the_students_own_unfinished_tasks_are_touched(student, open_tasks, make_user, seed, sql):
    theirs = seed.task(make_user(), "Theirs", due_date="2027-03-09")
    nothing = {"success": True, "revision_id": None, "summary": "Nothing was left to change", "left": 3}
    for chosen in ([theirs], [open_tasks["ahead"]], ["x", None, 2_000_000_000], "x", {"a": 1}):
        assert act(student, move=chosen) == act(student, archive=chosen) == nothing, chosen
    assert act(student) == nothing
    assert due(sql, theirs, open_tasks["ahead"]) == ["2027-03-09", "2027-03-20"]
    assert sql.scalar("SELECT count(*) FROM ai_revisions WHERE user_id = %s", student.user_id) == 0


def test_a_very_long_backlog_is_cut_on_the_page_but_all_means_all(student, seed, sql):
    for i in range(weekly_reset.SHOWN_OPEN + 5):
        seed.task(student.user_id, f"Old {i}", due_date="2027-01-05")
    text = text_of(student)
    assert "Still open: 35 tasks" in text and "…and 5 more." in text
    assert act(student, archive="all") | {"revision_id": 0} == {"success": True, "revision_id": 0, "summary": "Archived 35 tasks", "left": 0}


def test_the_buttons_work_without_javascript(student, open_tasks, sql):
    def press(**form):
        r = student.raw.post("/weekly-reset", data={"csrf_token": student.csrf, **form})
        return r.status_code, r.headers["Location"]
    page = student.raw.get("/weekly-reset").get_data(as_text=True)
    assert f'name="move" value="{open_tasks["thu"]}"' in page and 'name="archive" value="all"' in page and 'name="done" value="1"' in page
    assert press(move=open_tasks["thu"]) == (302, "/weekly-reset") and due(sql, open_tasks["thu"]) == ["2027-03-18"]
    assert press(archive="all") == (302, "/weekly-reset") and "Nothing left over" in text_of(student)
    assert press(done="1") == (302, "/dashboard")
    assert sql.scalar("SELECT weekly_reset_week FROM users WHERE id = %s", student.user_id) == date(2027, 3, 7)


# --------------------------------------------------------------------------- the archive
def test_an_archived_task_can_be_found_restored_and_exported(student, open_tasks, seed, sql):
    uid, task = student.user_id, open_tasks["tue"]
    step = seed.task(uid, "Step", parent_id=task)
    earlier = seed.task(uid, "Archived before", parent_id=task, is_deleted=1, archived_at="2027-01-01 00:00:00+00")
    act(student, archive=[task])
    assert [t["title"] for t in student.get("/planner/view").get_json()["archived"]] == ["Problem set", "Archived before"]
    assert {t["title"]: t["status"] for t in student.get("/planner/export?format=json").get_json()["tasks"]}["Problem set"] == "archived"
    kept = {t["title"]: t["archived_at"] for t in student.get("/settings/export?format=json").get_json()["tasks"]}
    assert kept["Problem set"] and kept["Lab report"] is None
    student.post("/api/settings/data/completed-tasks", json={"confirm": True})                  # deletes what is done or deleted, not what is archived
    r = student.post(f"/planner/restore/{task}")
    assert (r.status_code, r.get_json()) == (200, {"success": True, "restored": 2})
    assert sql("SELECT id, is_deleted FROM planner_tasks WHERE id = ANY(%s) ORDER BY id", [task, step, earlier]) == [
        {"id": task, "is_deleted": 0}, {"id": step, "is_deleted": 0}, {"id": earlier, "is_deleted": 1}]
    assert student.post(f"/planner/restore/{task}").status_code == 404


def test_a_revision_from_before_there_was_an_archive_can_still_be_undone(client, seed, sql):
    """Its snapshots don't have the field: that is no change made by hand."""
    task = seed.task(client.user_id, "Imported")
    revision = sql.insert("ai_revisions", user_id=client.user_id, kind="ingest", summary="Imported")
    snapshot = {"title": "Imported", "subject": "General", "notes": None, "due_date": None, "due_time": None, "estimated_minutes": 30,
                "priority": 2, "difficulty": sql.scalar("SELECT difficulty FROM planner_tasks WHERE id = %s", task), "completed": 0,
                "is_deleted": 0, "parent_id": None}
    from psycopg.types.json import Jsonb
    sql.insert("ai_revision_items", revision_id=revision, entity_type="task", entity_id=task, action="create", after_snapshot=Jsonb(snapshot))
    r = client.post(f"/api/intelligence/revisions/{revision}/undo", json={})
    assert r.status_code == 200 and sql.scalar("SELECT is_deleted FROM planner_tasks WHERE id = %s", task) == 1


# --------------------------------------------------------------------------- on the dashboard
@pytest.fixture
def today(make_client):
    c = make_client(noon_zone(), onboarding_completed=True)
    c.today = datetime.now(ZoneInfo(noon_zone())).date()
    c.html = lambda: c.raw.get("/dashboard").get_data(as_text=True)

    def beside_your_week():
        part = c.html().split('id="weekFix">')[1].split('id="weekStatus"')[0]
        return " ".join(re.sub(r"<[^>]*>?", " ", part).split()), part.count('class="btn')
    c.beside_your_week = beside_your_week
    return c


def test_the_dashboard_has_one_button_for_the_week_and_it_is_the_right_one(today, seed, sql):
    """Never two at once: a student who has fallen behind shouldn't have to find out which one is meant for that."""
    ago = lambda days: (today.today - timedelta(days=days)).isoformat()                           # noqa: E731
    assert today.beside_your_week() == ("", 0)                                                   # a new account
    seed.task(today.user_id, "Someday")
    assert today.beside_your_week() == ("Plan my week", 1)
    seed.task(today.user_id, "Sample", due_date=ago(9), is_sample=True)                          # sample data is nobody's week
    assert today.beside_your_week() == ("Rescue my week", 1) and 'href="/planner?rescue=1"' in today.html()
    essay = seed.task(today.user_id, "Essay", due_date=ago(9))
    assert today.beside_your_week() == ("Last week: a quiet one · 1 still open Skip Sort out last week", 1)
    assert today.post("/weekly-reset", json={"done": True}).get_json() == {"success": True}      # "Skip"
    assert today.beside_your_week() == ("Rescue my week", 1)
    week = sql.scalar("SELECT weekly_reset_week FROM users WHERE id = %s", today.user_id)
    assert week == weekly_reset.last_week(today.today, "sunday")[0]
    sql("UPDATE users SET weekly_reset_week = weekly_reset_week - 7 WHERE id = %s", today.user_id)            # a week later
    assert today.beside_your_week()[0].endswith("Sort out last week")
    first = weekly_reset.last_week(today.today, "sunday")[0]
    sql("UPDATE planner_tasks SET completed = 1, completed_at = %s WHERE id = %s", f"{first} 12:00:00", essay)
    assert today.beside_your_week() == ("Last week: 1 task done Look back Skip Rescue my week", 1)            # nothing is left, but something was done


def test_the_page_follows_the_students_settings(today, seed):
    seed.task(today.user_id, "Essay", due_date=(today.today - timedelta(days=9)).isoformat(), due_time="17:05")
    for starts_on in "sunday", "monday":
        today.post("/api/settings", json={"changes": {"week_start": starts_on, "time_format": "24h"}})
        first, after = weekly_reset.last_week(today.today, starts_on)
        page = today.raw.get("/weekly-reset").get_data(as_text=True)
        assert f"{first:%b} {first.day} – " in page and ", 17:05" in page and (after - first).days == 7


def test_it_waits_for_the_welcome_steps_and_never_takes_the_dashboard_down(make_client, today, seed, monkeypatch, caplog):
    newcomer = make_client(noon_zone(), onboarding_completed=False)
    for c in (newcomer, today):
        seed.task(c.user_id, "Essay", due_date=(today.today - timedelta(days=9)).isoformat())
    assert 'id="resetNote"' not in newcomer.raw.get("/dashboard").get_data(as_text=True)
    monkeypatch.setattr(weekly_reset, "look_back", lambda *_args: 1 / 0)
    assert today.raw.get("/dashboard").status_code == 200 and "Could not prepare the weekly reset" in caplog.text


# --------------------------------------------------------------------------- late tasks on the pages
def test_what_waits_is_one_line_on_the_dashboard_and_in_the_planner(today, seed):
    def ago(days):
        return (today.today - timedelta(days=days)).isoformat()
    ids = {title: seed.task(today.user_id, title, due_date=ago(days)) for title, days in
           (("Fresh", 1), ("Older", 4), ("Oldest", 40), ("Planned", 9), ("Planned by a step", 9), ("Planned later", 2))}
    step = seed.task(today.user_id, "Step", parent_id=ids["Planned by a step"])
    start = datetime.now(timezone.utc) + timedelta(hours=2)
    for task, days in (ids["Planned"], 0), (step, 0), (step, 1), (ids["Planned later"], 1):
        seed.event(today.user_id, "Study", f"{start + timedelta(days=days):%Y-%m-%d %H:%M:%S}", f"{start + timedelta(days=days, hours=1):%Y-%m-%d %H:%M:%S}",
                   source="ai", planner_task_id=task)
    view = today.get("/planner/view").get_json()
    assert sorted(view["waiting"]) == sorted([ids["Older"], ids["Oldest"]])
    page = today.html()
    before, waiting = page.split('<details class="waiting">')
    assert "2 tasks from earlier are waiting" in waiting.split("</details>")[0]
    assert "Oldest" not in before and before.count('aria-label="Mark “Fresh” complete"') == 1      # on the card, so not in the list
    assert all(title in before.split("From earlier</p>")[1] for title in ("Planned", "Planned by a step"))
    schedule = page.split('id="schedule"')[1].split("</main>")[0]
    assert "Planned later" not in schedule                              # it belongs to tomorrow, where its block is
    assert "Was due yesterday" in schedule and not re.search("overdue|danger", schedule, re.I)

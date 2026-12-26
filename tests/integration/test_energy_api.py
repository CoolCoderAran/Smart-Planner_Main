"""Energy for today over HTTP + PostgreSQL (backend/energy_api.py): a level moves the study blocks of today and is taken back
exactly, every level starts from the day as it was planned, what the student did since then stays, the plans of the week leave
such a day alone, the dashboard shows it, and nothing keeps a diary of it. How a day is planned: tests/unit/test_energy.py."""
import re
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

import calendar_engine
import energy
import energy_api
import revisions
from support.clock import noon_zone

HERE = noon_zone()                      # just after noon for the student: the afternoon is ahead
TZ = ZoneInfo(HERE)
TODAY = datetime.now(TZ).date()
TONIGHT = datetime.combine(TODAY + timedelta(days=1), time(), TZ)
WHEN = r"(tomorrow|[A-Z]\w+day), \d{1,2}:\d\d [AP]M"


def at(hour, day=0):
    return datetime.combine(TODAY + timedelta(days=day), time(int(hour), round(hour % 1 * 60)), TZ)


def utc(moment):
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def due(days):
    return (TODAY + timedelta(days=days)).isoformat()


@pytest.fixture
def student(make_client, seed, sql):
    """Three study blocks this afternoon, 80 minutes together, and one on the day after tomorrow."""
    c = make_client(HERE)
    c.tasks, c.blocks = {}, {}
    for title, minutes, days, hour, day in (("Vocabulary", 15, 5, 14, 0), ("Reading", 20, 5, 15, 0), ("Essay", 45, 6, 16, 0), ("Lab report", 50, 6, 17, 2)):
        c.tasks[title] = seed.task(c.user_id, title, estimated_minutes=minutes, due_date=due(days), due_time="20:00")
        c.blocks[title] = seed.event(c.user_id, f"Study: {title}", utc(at(hour, day)), utc(at(hour, day) + timedelta(minutes=minutes)),
                                     source="ai", planner_task_id=c.tasks[title])
    c.pick = lambda level: c.post("/api/energy", json={"level": level})
    c.level = lambda level: c.pick(level).get_json()["energy"]
    c.calendar = lambda: sql("""SELECT id, title, planner_task_id, start_time, end_time FROM events
                                 WHERE user_id = %s AND is_deleted = 0 ORDER BY start_time, id""", c.user_id)
    c.start = lambda title: sql.scalar("SELECT start_time FROM events WHERE id = %s AND is_deleted = 0", c.blocks[title])
    c.page = lambda: c.raw.get("/dashboard").get_data(as_text=True)
    return c


def minutes_today(rows):
    return sum((datetime.fromisoformat(r["end_time"]) - datetime.fromisoformat(r["start_time"])).seconds // 60
               for r in rows if r["start_time"] < utc(TONIGHT))


# --------------------------------------------------------------------------- a level, and back
def test_a_low_day_moves_the_heaviest_block_and_undo_brings_it_back(student, sql):
    before = student.calendar()
    r = student.pick("low")
    level = r.get_json()["energy"]
    assert r.status_code == 200 and (level["level"], level["undo"], level["minutes_left"]) == ("low", True, 35)
    assert level["note"]["head"] == "Lighter now: 35 instead of 80 min." and re.fullmatch(f"“Essay” moved to {WHEN}\\.", level["note"]["text"])
    after = student.calendar()
    assert student.start("Essay") >= utc(TONIGHT) and minutes_today(after) == 35
    moved = next(b for b in after if b["id"] == student.blocks["Essay"])                    # the event itself has moved
    assert moved["title"] == "Study: Essay" and [b for b in after if b != moved] == [b for b in before if b["id"] != moved["id"]]
    assert student.level(None) is None and student.calendar() == before
    assert sql.scalar("SELECT COUNT(*) FROM daily_energy WHERE user_id = %s", student.user_id) == 0
    assert student.level(None) is None                                                      # nothing left to take back


def test_a_block_with_a_name_of_its_own_keeps_it(student, sql):
    sql("UPDATE events SET title = 'Essay with Sam' WHERE id = %s", student.blocks["Essay"])
    student.level("low")
    assert student.start("Essay") >= utc(TONIGHT) and "Essay with Sam" in {b["title"] for b in student.calendar()}


def test_a_high_day_adds_work_and_every_level_starts_from_the_day_as_it_was(student, seed):
    history = seed.task(student.user_id, "History project", estimated_minutes=200, priority=1, due_date=due(6))
    before = student.calendar()
    student.level("low")
    high = student.level("high")
    assert high["note"]["head"] == "More today: 140 instead of 80 min." and high["minutes_left"] == 140
    assert re.fullmatch(r"“History project” comes on top, at \d{1,2}:\d\d [AP]M\.", high["note"]["text"])
    now = student.calendar()
    added = [b for b in now if b not in before]
    assert [b for b in now if b in before] == before and [(b["planner_task_id"], b["title"]) for b in added] == [(history, "Study: History project")]
    okay = student.level("okay")
    assert student.calendar() == before and okay["note"] == {"head": "As planned: 80 min of study today.", "text": ""} and okay["undo"] is False


def test_what_is_due_today_stays_and_gets_shorter(student, sql):
    sql("UPDATE planner_tasks SET due_date = %s, due_time = '23:00' WHERE user_id = %s", due(0), student.user_id)
    level = student.level("low")
    assert level["note"] == {
        "head": "Same work, lighter pace.", "text": "What’s left is due today. It’s in short blocks now, with breaks in between."}
    assert level["minutes_left"] == 80
    essay = [b for b in student.calendar() if b["planner_task_id"] == student.tasks["Essay"]]
    assert len(essay) == 2 and essay[0]["start_time"] == utc(at(16)) and {b["title"] for b in essay} == {"Study: Essay"}
    student.level(None)
    assert len(student.calendar()) == 4


def test_without_a_plan_the_day_gets_one(make_client, seed, sql):
    c = make_client(HERE)
    essay = seed.task(c.user_id, "Essay", estimated_minutes=60, due_date=due(0), due_time="23:30")
    level = c.post("/api/energy", json={"level": "okay"}).get_json()["energy"]
    assert re.fullmatch(r"Here’s your day: \d+ min of study\.", level["note"]["head"]) and level["note"]["text"].startswith("“Essay” comes first, at ")
    blocks = sql("SELECT planner_task_id, title, source, start_time FROM events WHERE user_id = %s AND is_deleted = 0", c.user_id)
    assert {(b["planner_task_id"], b["title"], b["source"]) for b in blocks} == {(essay, "Study: Essay", "ai")}
    assert all(b["start_time"] < utc(TONIGHT) for b in blocks) and c.post("/api/energy", json={"level": None}).status_code == 200
    assert sql.scalar("SELECT COUNT(*) FROM events WHERE user_id = %s AND is_deleted = 0", c.user_id) == 0


def test_without_a_task_there_is_nothing_to_plan(client):
    level = client.post("/api/energy", json={"level": "high"}).get_json()["energy"]
    assert level == {"level": "high", "undo": False, "minutes_left": 0,
                     "note": {"head": "Nothing to plan yet.", "text": "Add a task and pick your level again."}}


# --------------------------------------------------------------------------- what the student does in between
def test_a_block_moved_by_hand_stays_where_the_student_put_it(student, sql):
    student.level("low")
    mine = utc(at(11, day=3))
    sql("UPDATE events SET start_time = %s, end_time = %s, updated_at = now() WHERE id = %s", mine, utc(at(11.75, day=3)), student.blocks["Essay"])
    okay = student.level("okay")
    assert student.start("Essay") == mine and okay["minutes_left"] == 35 and student.start("Reading") == utc(at(15))


def test_a_block_whose_time_has_passed_stays_on_its_new_day(student, monkeypatch):
    """It was planned for four and went to another day. At half past five the student feels better: four o'clock is over."""
    student.level("low")
    moved = student.start("Essay")

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.combine(TODAY, time(17, 30), TZ).astimezone(tz)
    monkeypatch.setattr(energy_api, "datetime", Later)
    assert student.level("okay")["note"]["head"] == "As planned: no study blocks left today." and student.start("Essay") == moved


def test_all_blocks_of_a_task_that_has_begun_stay(student, seed, sql, monkeypatch):
    """The essay is due today and was cut in two. After the first half, the second half must not disappear."""
    sql("UPDATE planner_tasks SET due_date = %s, due_time = '23:00' WHERE id = %s", due(0), student.tasks["Essay"])
    student.level("low")
    halves = [b for b in student.calendar() if b["planner_task_id"] == student.tasks["Essay"]]
    assert len(halves) == 2

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.combine(TODAY, time(16, 10), TZ).astimezone(tz)
    monkeypatch.setattr(energy_api, "datetime", Later)
    student.level(None)
    assert [b for b in student.calendar() if b["planner_task_id"] == student.tasks["Essay"]] == halves


def test_a_block_dragged_at_the_same_moment_wins(student, sql, monkeypatch):
    before, real = student.calendar(), energy.replan

    def replan(*args, **kw):
        day = real(*args, **kw)
        sql("UPDATE events SET start_time = %s, end_time = %s, updated_at = now() WHERE id = %s", utc(at(20)), utc(at(20.75)), student.blocks["Essay"])
        return day
    monkeypatch.setattr(energy, "replan", replan)
    r = student.pick("low")
    assert (r.status_code, r.get_json()["code"]) == (409, "PLAN_STALE") and student.start("Essay") == utc(at(20))
    assert [b for b in student.calendar() if b["id"] != student.blocks["Essay"]] == [b for b in before if b["id"] != student.blocks["Essay"]]
    assert "How much energy do you have today?" in student.page()                          # and no level was saved


def test_a_task_finished_at_the_same_moment_gets_no_block(student, sql, monkeypatch):
    before, real = student.calendar(), energy.replan

    def replan(*args, **kw):
        day = real(*args, **kw)
        sql("UPDATE planner_tasks SET completed = 1 WHERE id = %s", student.tasks["Essay"])
        return day
    monkeypatch.setattr(energy, "replan", replan)
    r = student.pick("low")
    assert (r.status_code, r.get_json()["code"]) == (409, "PLAN_STALE") and student.calendar() == before


def test_a_block_dragged_while_a_level_is_taken_back_wins(student, sql, monkeypatch):
    student.level("low")
    moved, real = student.start("Essay"), revisions.plan_revert
    calls = []

    def plan_revert(*args, **kw):
        out = real(*args, **kw)
        if not calls:
            sql("UPDATE events SET title = 'Essay with Sam', updated_at = now() WHERE id = %s", student.blocks["Essay"])
        calls.append(1)
        return out
    monkeypatch.setattr(revisions, "plan_revert", plan_revert)
    r = student.pick(None)
    assert (r.status_code, r.get_json()["code"]) == (409, "PLAN_STALE") and student.start("Essay") == moved
    monkeypatch.undo()
    assert student.level(None) is None and student.start("Essay") == moved                  # it has been changed by hand since


def test_undone_in_the_history_means_no_level(student, sql):
    student.level("low")
    revision = sql.scalar("SELECT revision_id FROM daily_energy WHERE user_id = %s", student.user_id)
    assert student.post(f"/api/intelligence/revisions/{revision}/undo", json={}).status_code == 200
    assert student.start("Essay") == utc(at(16)) and "How much energy do you have today?" in student.page() and 'class="nudge"' in student.page()
    assert student.level("low")["note"]["head"] == "Lighter now: 35 instead of 80 min."


def test_a_level_can_be_changed_when_its_history_is_gone(student, sql):
    student.level("low")
    sql("DELETE FROM ai_revisions WHERE user_id = %s", student.user_id)                     # a hundred newer changes do that
    assert 'id="energyUndo" hidden' in student.page() and student.level("okay")["minutes_left"] == 35


def test_two_taps_at_once_leave_one_level_and_one_plan(student, at_once, sql):
    before = student.calendar()
    answers = at_once(*[lambda level=level: student.other_device().post("/api/energy", json={"level": level}) for level in ("low", "low", "low")])
    assert {r.status_code for r in answers} == {200}
    assert student.start("Essay") >= utc(TONIGHT) and len(student.calendar()) == len(before)
    assert student.level(None) is None and student.calendar() == before


# --------------------------------------------------------------------------- the other plans
def test_rebalance_week_does_not_fill_a_low_day_up_again(student, seed):
    seed.task(student.user_id, "Statistics", estimated_minutes=120, priority=1, due_date=due(2), due_time="09:00")

    def today_in(plan):
        return [b for b in plan["options"][0]["blocks"] if b["date"] == TODAY.isoformat()]
    assert sum(b["minutes"] for b in today_in(student.post("/api/intelligence/rebalance", json={"horizon_days": 7}).get_json())) > 35
    student.level("low")
    low = [b["id"] for b in student.calendar() if b["start_time"] < utc(TONIGHT)]
    plan = student.post("/api/intelligence/rebalance", json={"horizon_days": 7}).get_json()
    assert [(b["title"], b["minutes"], bool(b["why"]["text"])) for b in today_in(plan)] == [("Vocabulary", 15, True), ("Reading", 20, True)]
    assert all(o["day_metrics"][0]["scheduled_minutes"] == 35 and o["day_metrics"][0]["blocks"] == 2 for o in plan["options"])
    r = student.post("/api/intelligence/rebalance/apply", json={"proposal_id": plan["proposal_id"]})
    assert r.status_code == 200 and r.get_json()["kept"] >= 2
    after = student.calendar()
    assert [b["id"] for b in after if b["start_time"] < utc(TONIGHT)] == low and any("Statistics" in b["title"] for b in after)


def test_a_new_plan_moves_a_block_of_a_low_day_out_of_the_way(student, seed):
    """Somebody makes an appointment on top of it. The rest of the day stays."""
    student.level("low")
    seed.event(student.user_id, "Dentist", utc(at(14.75)), utc(at(16)), source="calendar")
    plan = student.post("/api/intelligence/rebalance", json={"horizon_days": 7}).get_json()
    assert student.post("/api/intelligence/rebalance/apply", json={"proposal_id": plan["proposal_id"]}).status_code == 200
    reading = student.start("Reading")
    assert student.start("Vocabulary") == utc(at(14)) and reading < utc(TONIGHT) and not utc(at(14.25)) < reading < utc(at(16))


def test_rescue_leaves_a_low_day_alone(student, seed):
    seed.task(student.user_id, "Statistics", estimated_minutes=240, priority=1, due_date=due(2), due_time="09:00")
    student.level("low")
    body = student.post("/api/rescue/propose", json={}).get_json()
    for p in body["plans"]:
        assert [b["title"] for b in p["option"]["blocks"] if b["date"] == TODAY.isoformat()] == ["Vocabulary", "Reading"], p["key"]
    assert student.post("/api/rescue/apply", json={"proposal_id": body["proposal_id"], "plan": "sprint"}).status_code == 200
    assert minutes_today(student.calendar()) == 35


def test_a_day_that_has_everything_in_it_leaves_nothing_to_plan(make_client, seed, sql):
    c = make_client(HERE)
    essay = seed.task(c.user_id, "Essay", estimated_minutes=45, due_date=due(5))
    c.post("/api/energy", json={"level": "high"})
    assert sql.scalar("SELECT COUNT(*) FROM events WHERE user_id = %s AND is_deleted = 0", c.user_id) == 1
    plan = c.post("/api/intelligence/rebalance", json={"horizon_days": 7}).get_json()
    assert [(b["task_id"], b["date"]) for b in plan["options"][0]["blocks"]] == [(essay, TODAY.isoformat())]
    assert c.post("/api/intelligence/rebalance/apply", json={"proposal_id": plan["proposal_id"]}).get_json()["kept"] == 1
    plans = c.post("/api/rescue/propose", json={}).get_json()["plans"]
    assert len(plans) == 3 and all([b["task_id"] for b in p["option"]["blocks"]] == [essay] for p in plans)


def test_an_okay_day_is_a_day_like_any_other(student, seed):
    seed.task(student.user_id, "Statistics", estimated_minutes=120, priority=1, due_date=due(1), due_time="09:00")
    student.level("okay")
    plan = student.post("/api/intelligence/rebalance", json={"horizon_days": 7}).get_json()
    assert any(b["title"] == "Statistics" and b["date"] == TODAY.isoformat() for b in plan["options"][0]["blocks"])


# --------------------------------------------------------------------------- reviews (FSRS)
def test_a_review_keeps_its_name_wherever_it_goes(make_client, seed, sql):
    c = make_client(HERE)
    exam = seed.task(c.user_id, "Biology", estimated_minutes=300, due_date=due(20))
    assert c.post("/api/fsrs/units", json={"task_id": exam, "enabled": True}).status_code == 200
    level = c.post("/api/energy", json={"level": "okay"}).get_json()["energy"]              # no plan yet: the review is due, so it gets a place
    titles = sql("SELECT title, planner_task_id FROM events WHERE user_id = %s AND is_deleted = 0", c.user_id)
    assert {"title": "Review: Biology", "planner_task_id": exam} in titles and level["undo"]
    # It is on the calendar now, so the next levels start from there. It is still a review, and a high day has it only once.
    sql("DELETE FROM events WHERE user_id = %s AND title NOT LIKE 'Review: %%'", c.user_id)
    sql("UPDATE daily_energy SET revision_id = NULL WHERE user_id = %s", c.user_id)
    for level, titles in (("low", ["Review: Biology"]), ("high", ["Review: Biology", "Study: Biology"])):
        c.post("/api/energy", json={"level": level})
        rows = sql("SELECT title, planner_task_id FROM events WHERE user_id = %s AND is_deleted = 0 ORDER BY title", c.user_id)
        assert ([r["title"] for r in rows], {r["planner_task_id"] for r in rows}) == (titles, {exam}), level


# --------------------------------------------------------------------------- calendars, limits, privacy
def test_a_connected_calendar_hears_of_every_change(student, sql, monkeypatch):
    pushes = []
    monkeypatch.setattr(calendar_engine, "schedule_push", pushes.append)
    google = sql.insert("calendar_connections", user_id=student.user_id, provider="google", external_calendar_id="me", can_write=True)
    sql("UPDATE events SET connection_id = %s, provider = 'google', external_id = 'g' || id, sync_status = 'synced' WHERE user_id = %s", google, student.user_id)

    def waiting():
        return [r["id"] for r in sql("SELECT id FROM events WHERE user_id = %s AND sync_status = 'pending'", student.user_id)]
    student.level("low")
    assert pushes == [student.user_id] and waiting() == [student.blocks["Essay"]]
    sql("UPDATE events SET sync_status = 'synced' WHERE user_id = %s", student.user_id)
    student.level(None)
    assert pushes == [student.user_id] * 2 and waiting() == [student.blocks["Essay"]]


@pytest.mark.parametrize("body", [{}, {"level": "great"}, {"level": 1}, {"level": ["low"]}, {"level": ""}, {"level": False}])
def test_only_the_three_levels_and_null_are_known(client, body):
    r = client.post("/api/energy", json=body)
    assert (r.status_code, r.get_json()["code"]) == (400, "VALIDATION_ERROR")


def test_levels_are_limited_but_never_taking_one_back(student, quota_used):
    student.level("low")
    quota_used(student.user_id, "energy plans", energy_api.PER_MINUTE)
    r = student.pick("high")
    assert (r.status_code, r.get_json()["code"]) == (429, "RATE_LIMITED") and student.start("Essay") >= utc(TONIGHT)
    assert student.level(None) is None and student.start("Essay") == utc(at(16))


def test_nobody_else_is_touched(student, make_client, anon):
    other, before = make_client(HERE), student.calendar()
    other.post("/api/energy", json={"level": "low"})
    assert student.calendar() == before and "How much energy do you have today?" in student.page()
    assert anon.post("/api/energy", json={"level": "low"}).status_code in (401, 403)


def test_there_is_no_diary(student, sql, caplog):
    """Only the latest level is kept: neither the history, nor the metrics, nor the log tells how somebody felt."""
    caplog.set_level("INFO")
    for level in ("low", "high", "low"):
        student.level(level)
    assert sql("SELECT day, level FROM daily_energy WHERE user_id = %s", student.user_id) == [{"day": TODAY, "level": "low"}]
    written = [str(r) for table in ("ai_revisions", "ai_request_metrics") for r in sql(f"SELECT * FROM {table} WHERE user_id = %s", student.user_id)]
    assert len(written) >= 4 and not re.search(r"\b(low|okay|high)\b", " ".join(written + [caplog.text]), re.I)
    assert "Planned today again: 35 min of study" in " ".join(written)


def test_a_guest_can_try_it(start_demo):
    guest = start_demo()
    level = guest.post("/api/energy", json={"level": "low"}).get_json()["energy"]
    assert level["level"] == "low" and level["note"]["head"]
    assert guest.post("/api/energy", json={"level": None}).get_json() == {"success": True, "energy": None}


# --------------------------------------------------------------------------- the dashboard
def test_the_dashboard_asks_and_then_shows_the_answer(student):
    page = student.page()
    assert 'class="nudge"' in page and "Energy today?" in page and page.count('aria-pressed="false"') >= 3 and 'aria-pressed="true"' not in page
    student.level("low")
    page = student.page()
    assert "Low energy · 35 min left today" in page and 'class="nudge is-low is-quiet"' in page and "Energy today?" not in page
    assert re.search(r'data-level="low" aria-pressed="true"', page) and "Lighter now: 35 instead of 80 min." in page
    assert 'id="energyUndo">Undo' in page and "Low energy today, and there’s room for that." in page


def test_the_advice_never_argues_with_the_level(student, seed):
    seed.task(student.user_id, "Leftover", due_date=due(-2))
    assert "is still waiting" in student.page()
    student.level("high")
    assert "You have energy today: start with the hardest task and get ahead." in student.page()
    for i in range(4):
        seed.task(student.user_id, f"Exam {i}", estimated_minutes=480, due_date=due(1))
    student.level("low")
    assert "Low energy and full days ahead" in student.page() and "No focus session yet" not in student.page()


def test_the_question_is_quiet_when_there_is_nothing_to_plan(client):
    page = client.raw.get("/dashboard").get_data(as_text=True)
    assert 'class="nudge is-quiet"' in page and "How much energy do you have today?" in page


def test_yesterdays_level_is_gone_today(student, sql):
    student.level("low")
    sql("UPDATE daily_energy SET day = %s WHERE user_id = %s", due(-1), student.user_id)
    assert "Energy today?" in student.page() and sql("SELECT * FROM daily_energy WHERE user_id = %s", student.user_id) == []
    # The plan that it made is the plan now: today starts from there.
    assert student.level("okay")["minutes_left"] == 35


def test_a_running_block_counts_for_the_time_that_is_left(student, seed):
    student.level("okay")
    now = datetime.now(TZ)
    seed.event(student.user_id, "Study: Essay", utc(now - timedelta(minutes=20)), utc(now + timedelta(minutes=10, seconds=30)), source="ai",
               planner_task_id=student.tasks["Essay"])
    seed.event(student.user_id, "Study: Essay", "not a time", utc(at(21)), source="ai", planner_task_id=student.tasks["Essay"])
    assert "Okay energy · 1 h 30 min left today" in student.page()


def test_the_dashboard_works_without_the_level(student, times_out, caplog):
    student.level("low")
    times_out("FROM daily_energy")
    r = student.raw.get("/dashboard")
    assert r.status_code == 200 and "Could not read today's energy" in caplog.text and "Vocabulary" in r.get_data(as_text=True)


def test_a_fresh_start_asks_again(make_client, sql):
    c = make_client(HERE, onboarding_completed=False)
    assert c.post("/api/onboarding/complete", json={"study_mode": "balanced", "sample": "semester"}).status_code == 200
    c.post("/api/energy", json={"level": "low"})
    assert sql.scalar("SELECT COUNT(*) FROM daily_energy WHERE user_id = %s", c.user_id) == 1
    assert c.post("/api/onboarding/clear-sample", json={}).status_code == 200
    assert sql.scalar("SELECT COUNT(*) FROM daily_energy WHERE user_id = %s", c.user_id) == 0


# --------------------------------------------------------------------------- what the student reads
def words(level, use_24h=False, titles=None, **day):
    now = datetime(2027, 1, 4, 10, 0, tzinfo=TZ)            # a Monday
    return energy_api.note(level, energy.Day(**day), {1: "Essay", 2: "Reading", 3: "Lab"} if titles is None else titles, now, 240, use_24h)


def spot(task, day=0, hour=14, minutes=30, id=None):
    start = datetime(2027, 1, 4 + day, hour, tzinfo=TZ)
    return energy.Block(task, start, start + timedelta(minutes=minutes), id)


@pytest.mark.parametrize("level, day, head, text", [
    ("low", dict(changes=[(spot(1, id=1), spot(1, 1, id=1))]), "Lighter now: 40 instead of 80 min.", "“Essay” moved to tomorrow, 2:00 PM."),
    ("low", dict(changes=[(spot(1, id=1), spot(1, 3, 9, id=1))]), "Lighter now: 40 instead of 80 min.", "“Essay” moved to Thursday, 9:00 AM."),
    ("low", dict(changes=[(spot(1, id=1), spot(1, 0, minutes=25, id=1)), (None, spot(1, 1))]), "Lighter now: 40 instead of 80 min.",
     "The rest of “Essay” moved to tomorrow, 2:00 PM."),
    ("low", dict(changes=[(spot(1, id=1), spot(1, 1, id=1)), (spot(2, id=2), spot(2, 1, 16, id=2))]), "Lighter now: 40 instead of 80 min.",
     "“Essay” and “Reading” moved to tomorrow."),
    ("low", dict(changes=[(spot(i, id=i), spot(i, i, id=i)) for i in (1, 2, 3)]), "Lighter now: 40 instead of 80 min.",
     "“Essay”, “Reading” and 1 more moved to later days."),
    ("low", dict(changes=[(spot(1, id=1), spot(1, minutes=25, id=1)), (None, spot(1, 0, 15))], why="stuck"), "Same work, lighter pace.",
     "The next days have no time for it before it’s due. It’s in short blocks now, with breaks in between."),
    ("low", dict(why="due"), "Your day stays as it is.", "What’s left is due today."),
    ("low", dict(why="empty", before=0, after=0), "Nothing is planned for the rest of today.", "Enjoy the lighter day."),
    ("low", dict(changes=[(None, spot(1))], fresh=True), "A light day: 40 min of study.", "“Essay” comes first, at 2:00 PM."),
    ("okay", dict(after=80), "As planned: 80 min of study today.", ""),
    ("okay", dict(before=0, after=0, fresh=True), "As planned: no study blocks left today.", ""),
    ("okay", dict(changes=[(None, spot(2, 0, 16)), (None, spot(1))], fresh=True), "Here’s your day: 40 min of study.", "“Essay” comes first, at 2:00 PM."),
    ("high", dict(after=140, changes=[(None, spot(2, 0, 16))]), "More today: 140 instead of 80 min.", "“Reading” comes on top, at 4:00 PM."),
    ("high", dict(after=140, changes=[(None, spot(2, 0, 16)), (spot(3, 2, id=3), spot(3, id=3))]), "More today: 140 instead of 80 min.",
     "“Reading” and “Lab” come on top."),
    ("high", dict(before=0, after=30, changes=[(None, spot(2))]), "30 min of study today.", "“Reading” comes on top, at 2:00 PM."),
    ("high", dict(why="limit"), "Your day is full already.", "More would go over your daily limit of 240 min."),
    ("high", dict(why="gap"), "There’s no free gap left today.", ""),
    ("high", dict(why="nothing"), "Nothing else is open.", "Every task has its time already, or waits for another one."),
])
def test_what_the_student_reads(level, day, head, text):
    assert words(level, **{"before": 80, "after": 40, **day}) == {"head": head, "text": text}


def test_times_and_titles_as_the_student_likes_them():
    move = dict(before=80, after=40, changes=[(spot(1, id=1), spot(1, 1, id=1))])
    assert words("low", use_24h=True, **move)["text"] == "“Essay” moved to tomorrow, 14:00."
    long = words("low", titles={1: "A title " * 20}, **move)["text"]
    assert len(long) < 100 and "…” moved to tomorrow" in long
    assert words("high", titles={}, before=0, after=0)["head"] == "Nothing to plan yet."

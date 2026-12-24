"""The reason for a study block over HTTP: the same one wherever the block is shown, right for blocks that were moved by hand,
and never in the way if it can't be told."""
from datetime import datetime, timedelta, timezone
from html import unescape
from zoneinfo import ZoneInfo

import pytest

import trust
from support.clock import noon_zone
from support.samples import RULES

HERE = noon_zone()                             # where these students live: midnight is 12 hours away
TODAY = datetime.now(ZoneInfo(HERE)).date()


@pytest.fixture
def student(make_client):
    c = make_client(HERE)
    c.post("/api/intelligence/preferences", json={"peak_start": "14:00", "peak_end": "16:00"})
    return c


@pytest.fixture
def block(student, seed):
    """``block(task, days, hour)``: a study block of 50 minutes at that hour of the student's day; returns its id."""
    def at(task, days, hour, title="Study: x", **cols):
        start = datetime.combine(TODAY + timedelta(days=days), datetime.min.time(), ZoneInfo(HERE)).replace(hour=hour).astimezone(timezone.utc)
        return seed.event(student.user_id, title, f"{start:%Y-%m-%d %H:%M:%S}", f"{start + timedelta(minutes=50):%Y-%m-%d %H:%M:%S}",
                          **{"source": "ai", "planner_task_id": task, **cols})
    return at


def due(days):
    return (TODAY + timedelta(days=days)).isoformat()


def feed(c):
    start = datetime.now(timezone.utc) - timedelta(days=1)
    r = c.get("/api/calendar/feed", query_string={"start": start.isoformat(), "end": (start + timedelta(days=20)).isoformat()})
    return {e["id"]: e["why"] for e in r.get_json()["feed"] if e["entity_type"] == "event"}


def on_row(c, task):
    return next(t for t in c.get("/planner/view").get_json()["tasks"] if t["id"] == task)["next_block"]["why"]


def test_a_block_has_the_same_reason_everywhere(student, seed, sql, block):
    essay = seed.task(student.user_id, "Essay", due_date=due(3), subject="English", priority=1)
    talk = seed.task(student.user_id, "Talk")
    sql.insert("task_dependencies", returning="task_id", user_id=student.user_id, task_id=talk, depends_on_task_id=essay)
    planned = block(essay, 1, 14)
    why = on_row(student, essay)
    assert why["facts"] == ["In your best focus hours", "Unlocks “Talk”", "2 days 9 h before it’s due"]
    assert (why["kind"], why["text"]) == ("peak", "In your best focus hours · 2 days 9 h before it’s due")
    assert student.get(f"/planner/task/{essay}/details").get_json()["blocks"][0]["why"] == why
    assert feed(student) == {planned: why}
    page = unescape(student.raw.get("/dashboard").get_data(as_text=True))
    assert f'<span class="sr-only">Why here: </span>{why["text"]}</span>' in page and " · ".join(why["facts"]) in page


def test_a_step_of_a_project_has_the_deadline_of_the_project(student, seed, block):
    project = seed.task(student.user_id, "Project", due_date=due(2), due_time="14:50")
    step = seed.task(student.user_id, "Step", parent_id=project)
    block(step, 1, 14)
    assert on_row(student, project)["facts"] == ["In your best focus hours", "1 day before it’s due"]


@pytest.mark.parametrize("hour, days, facts", [
    (14, 1, ["Your rule: No math after 7 PM", "In your best focus hours"]), (20, 1, ["Breaks your rule: No math after 7 PM"]),
    (20, 9, ["Fills a free slot"]),                                             # what rules see of the calendar ends after a week
])
def test_rules_are_named_when_they_have_something_to_do_with_the_block(student, seed, block, hour, days, facts):
    student.post("/api/rules", json={"lisp_code": RULES["no_late_math"]})
    math, other = seed.task(student.user_id, "Proof", subject="Math"), seed.task(student.user_id, "Poem", subject="English")
    block(math, days, hour)
    block(other, days, hour)
    assert on_row(student, math)["facts"] == facts
    assert not any("rule" in fact for fact in on_row(student, other)["facts"])


def test_a_rule_about_the_day_a_wish_and_a_rule_that_fails(student, seed, block):
    task = seed.task(student.user_id, "Essay")
    block(task, 1, 9)
    assert on_row(student, task)["text"] == "Fills a free slot"
    student.post("/api/rules", json={"lisp_code": '(defrule broken :soft "Broken." (slot) (/ 1 0))'})
    student.post("/api/rules", json={"lisp_code": '(defrule evenings-off :hard "Keep the evenings free." (slot) (<= (slot-end-hour slot) 18.0))'})
    assert on_row(student, task)["text"] == "Your rule: Keep the evenings free"
    student.post("/api/rules", json={"lisp_code": '(defrule mornings :soft "Study in the morning." (slot) (if (< (slot-hour slot) 12) 30 0))'})
    student.post("/api/rules", json={"lisp_code": '(defrule before-ten :soft "Best before ten." (slot) (if (< (slot-hour slot) 10) 40 0))'})
    assert on_row(student, task)["text"] == "Your wish: Best before ten"


def test_a_review_an_overdue_task_and_what_has_no_reason(student, seed, block):
    exam, late = seed.task(student.user_id, "Exam"), seed.task(student.user_id, "Library book", due_date=due(-1))
    review = block(exam, 1, 9, title="Review: Exam")
    catch_up = block(late, 1, 9)
    lecture = block(None, 1, 11, title="Lecture", source="calendar")
    day = seed.event(student.user_id, "Holiday", due(2), due(3), is_all_day=1, source="ai", planner_task_id=exam)
    over = block(exam, 0, 9)                                                    # (it is noon for this student)
    whys = feed(student)
    assert whys[review]["text"] == "A review before you’d forget it" and whys[catch_up]["text"] == "Overdue: time to catch up"
    assert whys[lecture] is None and whys[day] is None and whys[over] is None


def test_plans_come_with_reasons(student, seed):
    student.post("/api/rules", json={"lisp_code": RULES["no_morning_math"]})
    for title, subject in ("Proof", "Math"), ("Essay", "English"):
        seed.task(student.user_id, title, subject=subject, due_date=due(2), estimated_minutes=300, priority=1)
    plans = student.post("/api/rescue/propose", json={}).get_json()["plans"]
    assert len(plans) == 3
    for plan in plans:
        blocks = plan["option"]["blocks"]
        assert blocks and all(b["why"]["text"] and b["why"]["icon"] for b in blocks)
        assert plan["highlights"] and all(set(h) == {"title", "when", "why"} for h in plan["highlights"])
        rules = {b["title"]: [fact for fact in b["why"]["facts"] if fact.startswith("Your rule")] for b in blocks}
        assert rules == {"Proof": ["Your rule: No math before noon"], "Essay": []}
    options = student.post("/api/intelligence/rebalance", json={"iterations": 100}).get_json()["options"]
    assert options and all(b["why"]["text"] for option in options for b in option["blocks"])


def test_the_pages_work_without_reasons(student, seed, block, monkeypatch, caplog):
    task = seed.task(student.user_id, "Essay", due_date=due(3))
    planned = block(task, 0, 21)

    def broken(conn, *_args):
        conn.execute("SELECT no_such_column")
    monkeypatch.setattr(trust, "_for_blocks", broken)
    assert on_row(student, task) is None and feed(student) == {planned: None}
    page = student.raw.get("/dashboard")
    assert page.status_code == 200 and "Study: x" in page.get_data(as_text=True) and "Why here" not in page.get_data(as_text=True)
    assert "Reasons for study blocks failed" in caplog.text

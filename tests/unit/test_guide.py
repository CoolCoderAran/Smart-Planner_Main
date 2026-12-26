"""The guide promises that its examples work: every quick-add line goes through the real parser and every rule
through the real rule engine, with a slot it must allow and one it must not."""
from datetime import date

import pytest

import guide
import planner_nlp
from lisp_engine import validate_program
from lisp_engine.domain import Event, Now, Prefs, Slot, State, Task, UserProfile

WEDNESDAY = date(2027, 1, 6)
READS_AS = {
    "Lab report fri 5pm p1 #bio 45m": dict(title="Lab report", due_date="2027-01-08", due_time="17:00", priority=1, subject="Bio", estimated_minutes=45),
    "Read chapter 4 tomorrow 30m": dict(title="Read chapter 4", due_date="2027-01-07", estimated_minutes=30),
    "Essay outline in 3 days high priority 2 hours": dict(title="Essay outline", due_date="2027-01-09", priority=1, estimated_minutes=120),
    "Problem set every mon/wed 8pm #calc 1h": dict(title="Problem set", recurrence="weekly:mon,wed", due_time="20:00", estimated_minutes=60),
    "Write up results after “Run experiment” 1h30": dict(title="Write up results", depends_on=[{"title": "Run experiment", "id": 7}], estimated_minutes=90),
    "Study guide wed of week 3 #history": dict(title="Study guide", due_date="2027-01-27", subject="History"),
    "Study group thu 3-4pm": dict(title="Study group", due_date="2027-01-07", due_time="15:00", estimated_minutes=60),
    "Review “The Day After Tomorrow” by friday !": dict(title="Review “The Day After Tomorrow”", due_date="2027-01-08", priority=1),
}


@pytest.mark.parametrize("text", [text for text, _meaning in guide.QUICK_ADD])
def test_quick_add_examples_read_as_the_guide_says(text):
    parsed = planner_nlp.parse(text, WEDNESDAY, now_minutes=600, semester_start=date(2027, 1, 11), tasks=[{"id": 7, "title": "Run experiment"}])
    assert {key: parsed[key] for key in READS_AS[text]} == READS_AS[text] and not parsed["warnings"]


def slot(hour, day=2, load=0, minutes=60):
    """A slot of an hour on a day counted from Monday."""
    start = day * 1440 + int(hour * 60)
    return Slot(start, start + minutes, day, load, f"day{day}")


MATH, ESSAY = Task(1, "Problem set", "math", difficulty=3), Task(2, "Essay", "History", difficulty=1)
EXAM = State({2: (Event("Chemistry Exam", 2 * 1440 + 540, 2 * 1440 + 660), Event("Lunch", 2 * 1440 + 720, 2 * 1440 + 780))})
# rule -> ((task, slot, previous block, what it answers), ...)
ANSWERS = {
    "no-late-math": ((MATH, slot(18), None, True), (MATH, slot(18.5), None, False), (ESSAY, slot(20), None, True)),
    "sunday-mornings-off": ((MATH, slot(9, day=6), None, False), (MATH, slot(12, day=6), None, True), (MATH, slot(9, day=5), None, True)),
    "three-hours-a-day": ((MATH, slot(15, load=120), None, True), (MATH, slot(15, load=121), None, False)),
    "rest-after-exams": ((MATH, slot(11.25), None, False), (MATH, slot(11.5), None, True), (MATH, slot(8), None, True), (MATH, slot(13), None, True)),
    "hard-work-at-my-peak": ((MATH, slot(10), None, 40), (MATH, slot(15), None, 0), (ESSAY, slot(10), None, 0)),
    "fewer-switches": ((MATH, slot(10), ESSAY, -40), (MATH, slot(10), MATH, 0), (MATH, slot(10), None, 0)),
}


@pytest.mark.parametrize("example", guide.RULES, ids=lambda example: example["name"])
def test_rule_examples_do_what_their_title_says(example):
    rule = validate_program(example["code"])
    assert (rule.name, rule.kind) == (example["name"], example["kind"])
    for task, where, before, expected in ANSWERS[example["name"]]:
        values = (task, where, EXAM, before, Prefs(), Now(480), UserProfile())
        assert (rule.allows(values) if rule.kind == "hard" else rule.score(values)) == expected, (task.title, where.lisp_repr())


@pytest.mark.parametrize("example", guide.RULES, ids=lambda example: example["name"])
def test_rule_examples_survive_being_pasted_into_the_planners_bar(example):
    """The bar is one line of at most 500 characters: a browser turns line breaks into spaces or drops them."""
    line = "/rule " + example["code"]
    assert len(line) <= 500
    for pasted in (line.replace("\n", " "), line.replace("\n", "")):
        parsed = planner_nlp.parse(pasted, WEDNESDAY)
        assert parsed["mode"] == "rule" and validate_program(parsed["rule_text"]).name == example["name"]


def test_both_kinds_of_rules_are_shown():
    assert {example["kind"] for example in guide.RULES} == {"hard", "soft"}

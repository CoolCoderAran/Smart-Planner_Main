"""Planner quick-add fast-parser (backend/planner_nlp.py) and its JavaScript twin.

The cases live in tests/fixtures/planner_nlp_cases.json and run against both parsers
(static/planner_nlp.js via tests/unit/js/planner_nlp.test.js), so typed and dictated input mean
exactly the same thing in the browser and on the server.
"""
import json
import os
import re
import shutil
import subprocess
from datetime import date, timedelta

import pytest

import planner_nlp
from relative_dates import resolve_relative_date

HERE = os.path.dirname(os.path.abspath(__file__))
FIXTURES = json.load(open(os.path.join(HERE, "..", "fixtures", "planner_nlp_cases.json"), encoding="utf-8"))
CTX = FIXTURES["context"]
EMPTY = {"mode": "task", "priority": None, "due_date": None, "due_time": None, "estimated_minutes": None,
         "subject": None, "tags": [], "recurrence": None, "depends_on": [], "rule_text": None, "warnings": 0}


def run(text, overrides=None):
    ctx = dict(CTX, **(overrides or {}))
    sem = ctx.get("semester_start")
    return planner_nlp.parse(text, date.fromisoformat(ctx["today"]), now_minutes=ctx["now_minutes"],
                             semester_start=date.fromisoformat(sem) if sem else None,
                             courses=ctx["courses"], tasks=ctx["tasks"])


@pytest.mark.parametrize("case", FIXTURES["cases"], ids=[c["text"] for c in FIXTURES["cases"]])
def test_fixture(case):
    got = run(case["text"], case.get("context"))
    want = dict(EMPTY, **case["expect"])
    got_cmp = dict(got, warnings=len(got["warnings"]))
    assert {k: got_cmp[k] for k in want} == want
    assert all(case["text"][s["start"]:s["end"]] == s["text"] for s in got["spans"])


@pytest.mark.parametrize("case", FIXTURES["cases"], ids=[c["text"] for c in FIXTURES["cases"]])
def test_dates_agree_with_relative_dates(case):
    """Every date span means exactly what the syllabus importer's resolver says it means."""
    ctx = dict(CTX, **case.get("context", {}))
    for span in run(case["text"], case.get("context"))["spans"]:
        if span["kind"] != "date" or re.search(r"\b(eow|eom|this|\d+(st|nd|rd|th)|weekend)$", span["text"], re.IGNORECASE):       # only the bar knows these
            continue
        sem = date.fromisoformat(ctx["semester_start"]) if "week" in span["text"] else None         # (a syllabus may be older than today, a new task isn't)
        resolved = resolve_relative_date(span["text"], date.fromisoformat(ctx["today"]), sem)
        assert resolved is not None, span
        if resolved.date.isoformat() == ctx["today"] and span["value"] != ctx["today"]:                  # "wed 3pm", on a Wednesday evening
            assert case["expect"]["due_time"] < "18:00" and span["value"] == (resolved.date + timedelta(days=7)).isoformat(), span
        else:
            assert resolved.date.isoformat() == span["value"], span


def test_javascript_twin_agrees_on_every_fixture():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    out = subprocess.run([node, os.path.join(HERE, "js", "planner_nlp.test.js")], capture_output=True, text=True,
                         timeout=60)
    failures = [line for line in out.stdout.splitlines() if line.startswith("FAIL")]
    assert out.returncode == 0 and not failures, "\n".join(failures) or out.stderr[-500:]
    assert f"{len(FIXTURES['cases']) + 1} passed, 0 failed" in out.stdout


def test_spans_cover_exactly_the_parsed_text():
    text = "Lab report due fri 5pm p1 #bio for 1.5h"
    out = run(text)
    assert [(s["kind"], s["text"]) for s in out["spans"]] == [
        ("date", "due fri"), ("time", "5pm"), ("priority", "p1"), ("tag", "#bio"), ("duration", "for 1.5h")]
    assert all(text[s["start"]:s["end"]] == s["text"] for s in out["spans"])


def test_next_occurrence():
    wed = date(2027, 1, 6)
    assert planner_nlp.next_occurrence("daily", wed) == wed
    assert planner_nlp.next_occurrence("weekly:mon,fri", wed) == date(2027, 1, 8)
    assert planner_nlp.next_occurrence("weekly:wed", wed) == wed
    assert planner_nlp.next_occurrence(None, wed) == planner_nlp.next_occurrence("weekly", wed) == wed
    assert planner_nlp.next_occurrence("weekly:someday", wed) == wed                     # an old row nobody can read


@pytest.mark.parametrize("text", ["", "   ", "!!!!", "#", "after \"", "12/45", "2027-02-30", "every", "week 99", "p0",
                                  "99:99", "13pm", "\x00\x07", "🙂" * 50, "a" * 2000, "((((", "p1 p2 p3", "#" * 30,
                                  "due due due", "at at at 5pm", "\u202e reversed", "tomorrow" * 40])
def test_garbage_never_raises(text):
    out = run(text)
    assert isinstance(out["title"], str)
    assert all(0 <= s["start"] <= s["end"] <= len(text) for s in out["spans"])


def test_impossible_dates_and_times_are_ignored_not_guessed():
    assert run("2027-02-30 thing")["due_date"] is None
    assert run("13pm call")["due_time"] is None
    assert run("Lab 25h")["estimated_minutes"] is None


# --------------------------------------------------------------------------- dictation + typing styles
@pytest.mark.parametrize("text, minutes", [
    ("Essay 45m", 45), ("Essay 45 min", 45), ("Essay 45 minutes", 45), ("Essay 1.5h", 90), ("Essay 1.5 hours", 90),
    ("Essay 1h30", 90), ("Essay for an hour and a half", 90), ("Essay half an hour", 30), ("Essay two hours", 120),
    ("Essay 2 hr 15 min", 135), ("Essay 2h", 120)])
def test_duration_spellings(text, minutes):
    assert run(text)["estimated_minutes"] == minutes
    assert run(text)["title"] == "Essay"


@pytest.mark.parametrize("text, priority", [
    ("Essay p1", 1), ("Essay P2", 2), ("Essay p3", 3), ("Essay !", 1), ("Essay !!!", 1), ("Essay high priority", 1),
    ("Essay low priority", 3), ("urgent Essay", 1), ("Essay p4", None), ("Essay p0", None)])
def test_priority_spellings(text, priority):
    assert run(text)["priority"] == priority


@pytest.mark.parametrize("text, rule", [("/rule no math after 7pm", "no math after 7pm"), ("/rule", ""),
                                        ("/RULE  Front-load P1 on Tuesdays ", "Front-load P1 on Tuesdays")])
def test_rule_mode_keeps_the_sentence_for_the_rule_compiler(text, rule):
    out = run(text)
    assert out["mode"] == "rule" and out["rule_text"] == rule
    assert out["due_date"] is None and out["priority"] is None     # nothing is parsed out of a rule


def test_a_part_of_the_day_is_shown_once():
    kinds = [[(s["kind"], s["text"].strip(), s["value"]) for s in run(text)["spans"]] for text in ("Essay monday morning", "Essay monday morning at 8")]
    assert kinds == [[("date", "monday", "2027-01-11"), ("time", "morning", "09:00")], [("date", "monday", "2027-01-11"), ("time", "at 8", "08:00")]]


def test_from_three_to_four_is_one_piece():
    out = run("Meet Wed. 3-4pm")
    assert [(s["kind"], s["text"], s["value"]) for s in out["spans"]] == [("date", "Wed.", "2027-01-13"), ("range", "3-4pm", "15:00-16:00")]


def test_tags_resolve_to_known_courses_and_keep_unknown_tags():
    out = run("Lab #bio #robotics @lib")
    assert out["subject"] == "Biology"
    assert out["tags"] == ["#bio", "#robotics", "@lib"]

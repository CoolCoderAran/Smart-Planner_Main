"""Planner quick-add fast-parser (backend/planner_nlp.py).

The cases live in tests/fixtures/planner_nlp_cases.json and are also run against the JavaScript
twin (static/planner_nlp.js) by tests/browser/planner_nlp.test.js, so both parsers agree.

    python -m pytest tests/test_planner_nlp.py -q
"""
import json
import os
from datetime import date

import pytest

import planner_nlp
from relative_dates import resolve_relative_date

FIXTURES = json.load(open(os.path.join(os.path.dirname(__file__), "fixtures", "planner_nlp_cases.json")))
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


@pytest.mark.parametrize("case", FIXTURES["cases"], ids=[c["text"] for c in FIXTURES["cases"]])
def test_dates_agree_with_relative_dates(case):
    """Every date span means exactly what the syllabus importer's resolver says it means."""
    ctx = dict(CTX, **case.get("context", {}))
    sem = date.fromisoformat(ctx["semester_start"]) if ctx.get("semester_start") else None
    for span in run(case["text"], case.get("context"))["spans"]:
        if span["kind"] != "date" or span["text"].lower().strip() in ("eow", "eom"):
            continue
        resolved = resolve_relative_date(span["text"], date.fromisoformat(ctx["today"]), sem)
        assert resolved is not None and resolved.date.isoformat() == span["value"], span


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


def test_garbage_never_raises():
    for text in ["", "   ", "!!!!", "#", "after \"", "12/45", "2027-02-30", "every", "week 99", "p0", "99:99", "13pm"]:
        out = run(text)
        assert isinstance(out["title"], str)
    assert run("2027-02-30 thing")["due_date"] is None
    assert run("13pm call")["due_time"] is None

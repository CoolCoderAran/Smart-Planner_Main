"""Fuzzing the text front doors: the quick-add parser (Python, and differentially against its
JavaScript twin), the relative-date resolver, the Lisp reader, and the reader of half-finished AI
replies. None of them may ever raise on arbitrary input, and every value they return must be
well-formed."""
import json
import os
import random
import re
import shutil
import subprocess
from datetime import date

import pytest
from hypothesis import given
from hypothesis import strategies as st

import planner_nlp
from lisp_engine import LispError, read_all
from openai_client import partial_text
from relative_dates import resolve_relative_date

TODAY = date(2027, 1, 6)
SEMESTER = date(2027, 1, 11)
COURSES = ["Biology", "Calculus", "AP Chem"]
TASKS = [{"id": 7, "title": "Data cleaning"}, {"id": 9, "title": "Draft results section"}]
VOCAB = ["due", "by", "on", "fri", "Friday", "next", "tue", "tomorrow", "tmrw", "tonight", "in", "3", "two", "days", "weeks",
         "week", "end of month", "end of next week", "eow", "eom", "5pm", "5:30 p.m.", "17:30", "noon", "midnight", "at",
         "for", "1.5h", "45m", "2 hr 15 min", "an hour and a half", "half an hour", "p1", "P2", "p3", "p4", "!", "!!!",
         "#bio", "#calc", "!calc", "@lib", "every", "monday", "weekday", "daily", "weekly", "after", '"Data cleaning"',
         "12/5", "2/30", "May 3", "3 Jan", "2027-02-03", "2027-02-30", "week 3", "wed of week 2", "high priority",
         "urgent", "um,", "uh", "add", "a", "lab", "report", "/rule", "five", "thirty", "forty five", "pm", "o'clock", "🧪",
         "Ünïcødé", ",", ".", "(", ")", "\"", "'", "\n", "\t", "13pm", "99:99", "0", "-1", "999999"]
texts = st.one_of(st.text(max_size=160), st.lists(st.sampled_from(VOCAB), max_size=16).map(" ".join))


def parse(text):
    return planner_nlp.parse(text, TODAY, now_minutes=1080, semester_start=SEMESTER, courses=COURSES, tasks=TASKS)


@given(texts)
def test_the_quick_add_parser_never_raises_and_returns_well_formed_fields(text):
    out = parse(text)
    assert isinstance(out["title"], str) and out["mode"] in ("task", "rule")
    assert out["priority"] in (None, 1, 2, 3)
    assert out["estimated_minutes"] is None or 0 < out["estimated_minutes"] <= 24 * 60
    if out["due_date"] is not None:
        date.fromisoformat(out["due_date"])
    if out["due_time"] is not None:
        assert re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", out["due_time"])
    assert out["recurrence"] is None or re.fullmatch(r"daily|weekly:(mon|tue|wed|thu|fri|sat|sun)(,(mon|tue|wed|thu|fri|sat|sun))*",
                                                      out["recurrence"])
    assert all(dep["id"] in (7, 9) for dep in out["depends_on"] if dep.get("id") is not None)
    last_end = 0
    for span in out["spans"]:                                  # ordered, non-overlapping, and exactly the matched text
        assert last_end <= span["start"] <= span["end"] <= len(text)
        assert text[span["start"]:span["end"]] == span["text"]
        last_end = span["end"]


@given(st.text(max_size=120), st.dates(min_value=date(1990, 1, 1), max_value=date(2100, 12, 31)),
       st.one_of(st.none(), st.dates(min_value=date(1990, 1, 1), max_value=date(2100, 12, 31))))
def test_the_relative_date_resolver_never_raises(text, anchor, semester):
    resolved = resolve_relative_date(text, anchor, semester)
    assert resolved is None or isinstance(resolved.date, date)


@given(st.text(max_size=300))
def test_the_lisp_reader_only_ever_raises_lisp_errors(text):
    try:
        read_all(text)
    except LispError:
        pass


TWIN = r"""
const P = require(process.argv[1]);
const cases = JSON.parse(require("fs").readFileSync(process.argv[2], "utf8"));
const out = cases.map(t => {
  try {
    const r = P.parse(t, { today: "2027-01-06", nowMinutes: 1080, semesterStart: "2027-01-11",
                           courses: ["Biology", "Calculus", "AP Chem"],
                           tasks: [{ id: 7, title: "Data cleaning" }, { id: 9, title: "Draft results section" }] });
    return { ok: true, r };
  } catch (e) { return { ok: false, error: String(e) }; }
});
process.stdout.write(JSON.stringify(out));
"""
FIELDS = ("mode", "title", "priority", "due_date", "due_time", "estimated_minutes", "subject", "tags", "recurrence",
          "rule_text", "depends_on")


def test_python_and_javascript_parsers_agree_on_random_input(tmp_path):
    """Differential fuzz: 600 random inputs through both twins in one Node process."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    rng = random.Random(20261222)
    cases = [" ".join(rng.choice(VOCAB) for _ in range(rng.randint(1, 12))) for _ in range(500)]
    cases += ["".join(rng.choice("abc 0123456789:/#!@p.,-'\"") for _ in range(rng.randint(1, 30))) for _ in range(100)]
    path = tmp_path / "cases.json"
    path.write_text(json.dumps(cases))
    twin = os.path.join(os.path.dirname(__file__), "..", "..", "static", "planner_nlp.js")
    out = subprocess.run([node, "-e", TWIN, os.path.abspath(twin), str(path)], capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr[-800:]
    disagreements = []
    for text, js in zip(cases, json.loads(out.stdout)):
        py = parse(text)
        assert js["ok"], (text, js.get("error"))
        diff = {f: (py[f], js["r"][f]) for f in FIELDS if py[f] != js["r"][f]}
        if diff:
            disagreements.append((text, diff))
    assert not disagreements, "\n".join(f"{t!r}: {d}" for t, d in disagreements[:10])


# --------------------------------------------------------------------------- replies that are still arriving
@given(st.text(max_size=40), st.text(max_size=80), st.booleans(), st.integers(0, 3))
def test_a_reply_only_ever_grows_while_it_arrives(before, message, ascii_only, indent):
    content = json.dumps({"before": [{"message": before}], "message": message, "after": before}, ensure_ascii=ascii_only, indent=indent or None)
    seen = ""
    for cut in range(len(content) + 1):
        now = partial_text(content[:cut], "message")
        assert now.startswith(seen), (seen, now)          # what is on the student's screen never changes
        seen = now
    assert seen == message


@given(st.text(max_size=60))
def test_a_reply_that_is_no_json_object_has_no_text(content):
    assert partial_text(content, "message") == "" and partial_text(f"[{content}", "message") == ""

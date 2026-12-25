"""Syllabus ingest without a database (backend/syllabus_ingest.py): normalization of a realistic
Structured Outputs payload (deterministic dates beat a wrong AI date, cycles are broken, unknown
references dropped, warnings explain), the model call's anchor and refusals, and PDF text
extraction."""
import random
import re
from datetime import date

import pytest
from pypdf import PageObject

import openai_client
import syllabus_ingest
from support.documents import make_pdf
from support.fakes import FakeOpenAI, completion
from support.samples import SYLLABUS_EXTRACTION as REALISTIC
from task_dag import validate_dag

ANCHOR = date(2026, 1, 14)            # Wednesday
SEMESTER = date(2026, 1, 12)          # Monday, week 1



@pytest.fixture(scope="module")
def parsed():
    return syllabus_ingest.SyllabusExtraction.model_validate(REALISTIC)


@pytest.fixture(scope="module")
def preview(parsed):
    return syllabus_ingest.normalize_extraction(parsed, ANCHOR, SEMESTER)


def items(preview):
    return {it["ref"]: it for it in preview["items"]}


def test_a_wrong_ai_date_is_corrected_by_the_deterministic_rule(preview):
    t1 = items(preview)["t1"]
    assert t1["due_date"] == "2026-01-16" and t1["date_source"] == "rule:upcoming_weekday"


def test_semester_weeks_stated_times_and_subtask_dates(preview):
    t3 = items(preview)["t3"]
    assert t3["due_date"] == "2026-01-30" and t3["due_time"] == "10:00"
    assert t3["subtasks"][0]["due_date"] == "2026-01-26"            # resolved from its own expression
    assert t3["subtasks"][1]["due_date"] == "2026-01-30"            # inherits the parent's date


def test_other_dates_times_and_priorities(preview):
    it = items(preview)
    assert it["t2"]["due_date"] == "2026-01-20" and it["t4"]["due_date"] == "2026-01-31"
    assert it["t5"]["due_date"] == "2026-03-05" and it["t5"]["due_time"] == "23:59"
    assert it["t3"]["priority"] == 1 and it["t2"]["priority"] == 3


def test_the_result_is_a_dag_with_the_cycle_broken_and_unknown_refs_dropped(preview):
    it = items(preview)
    edges = [(i["ref"], d) for i in preview["items"] for d in i["depends_on"]]
    assert preview["dag_valid"] is True and validate_dag(list(it), edges) is not None
    assert ("t3", "t1") in edges and ("t3", "t2") in edges
    assert not (("t4", "t5") in edges and ("t5", "t4") in edges)
    assert "t9" not in it["t5"]["depends_on"]


def test_warnings_are_about_the_coursework_and_not_about_our_own_bookkeeping(preview):
    text = " ".join(preview["warnings"])
    assert re.search(r"“.+” and “.+” were waiting for each other\. Now “.+” doesn’t wait any more\.", text)
    assert not re.search(r"\bt\d\b|->|AI date|ref|depend", text), text


def coursework(anchor, semester=None, **dates):
    extraction = {**REALISTIC, "notes": [], "items": [
        {**REALISTIC["items"][0], "ref": words, "title": words, "due_expression": words.replace("_", " "), "due_date": iso, "depends_on": [], "subtasks": []}
        for words, iso in dates.items()]}
    out = syllabus_ingest.normalize_extraction(syllabus_ingest.SyllabusExtraction.model_validate(extraction), anchor, semester)
    return {it["ref"]: it["due_date"] for it in out["items"]}, [it["ref"] for it in out["items"] if it["is_over"]]


def test_a_syllabus_read_during_the_semester_keeps_its_dates_in_this_year():
    """“Oct 1”, read on October 20, used to become October 1 of next year, against the AI, which had it right."""
    october, right = date(2026, 10, 20), {"Oct_1": "2026-10-01", "Dec_10": "2026-12-10"}
    assert coursework(october, **right) == (right, ["Oct_1"])
    assert coursework(october, Oct_1=None, Dec_10=None) == (right, ["Oct_1"])                           # if the AI has no date
    assert coursework(october, date(2026, 8, 31), Oct_1="2027-10-01", Dec_10="2025-12-10") == (right, ["Oct_1"])      # we know when it began
    assert coursework(october, date(2025, 9, 1), **right) == (right, ["Oct_1"])                         # last year's semester start says nothing
    assert coursework(date(2026, 9, 10), May_20="2027-05-20", Sep_1="2026-09-01") == ({"May_20": "2027-05-20", "Sep_1": "2026-09-01"}, ["Sep_1"])
    assert coursework(date(2026, 12, 15), Sep_1="2026-09-01", Aug_30=None)[0] == {"Sep_1": "2026-09-01", "Aug_30": "2027-08-30"}     # the AI knows best
    assert coursework(date(2026, 12, 25), date(2027, 1, 11), Jan_15="2027-01-15", May_4=None, Dec_30=None)[0] == {
        "Jan_15": "2027-01-15", "May_4": "2027-05-04", "Dec_30": "2026-12-30"}                          # before the semester begins
    assert coursework(october, Oct_1="1926-10-01")[0] == {"Oct_1": "2026-10-01"}                        # an AI in the wrong century isn't believed


def test_the_model_call_carries_the_date_anchor(parsed, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-key")
    fake = FakeOpenAI(completion(parsed=parsed))
    result = syllabus_ingest.extract_with_ai("Syllabus text " * 5, ANCHOR, "America/Chicago", SEMESTER, fake)
    system = fake.calls[0]["messages"][0]["content"]
    assert result.parsed.course_name.startswith("PSYC")
    assert fake.calls[0]["response_format"] is syllabus_ingest.SyllabusExtraction
    assert "current_date: 2026-01-14 (Wednesday)" in system and "timezone: America/Chicago" in system
    assert "semester_start_date: 2026-01-12" in system


def test_a_refusal_raises_airefusal(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-key")
    with pytest.raises(openai_client.AIRefusal):
        syllabus_ingest.extract_with_ai("Syllabus text " * 5, ANCHOR, "UTC", SEMESTER,
                                        FakeOpenAI(completion(refusal="I can't help with that.")))


def test_text_is_extracted_from_a_real_pdf():
    text = syllabus_ingest.extract_pdf_text(make_pdf(["PSYC 101 Syllabus", "Problem Set 1 due Friday", "Midterm Exam: Week 3"]))
    assert "Problem Set 1 due Friday" in text and "Midterm Exam" in text


@pytest.mark.parametrize("data", [b"not a pdf at all", b"", b"%PDF-1.4\n%%EOF", b"\x00" * 64])
def test_non_pdf_and_empty_uploads_are_rejected_cleanly(data):
    with pytest.raises(syllabus_ingest.IngestInputError):
        syllabus_ingest.extract_pdf_text(data)


SHOW = b"BT /F1 12 Tf (aaaaaaaa) Tj ET\n"


@pytest.mark.parametrize("data, seconds, why", [
    (make_pdf(content=b"0" * 80_000_000), 90, "LimitReachedError"),                     # 78 KB that unpack to 80 MB
    (make_pdf(content=SHOW * 140_000), 90, "LimitReachedError"),                        # 13 KB with 700,000 operations
    (make_pdf(content=b"[1 1 1 1 1 1 1 1] TJ\n" * 20_000, pages=60), 0.3, "TooSlow"),   # one page 60 times
    (make_pdf(["x"]).replace(b"/Kids [3 0 R ]", b"/Kids [2 0 R ]"), 90, "PdfReadError"), # a page tree that contains itself
])
def test_a_small_hostile_pdf_is_refused_soon(data, seconds, why, monkeypatch, caplog):
    monkeypatch.setattr(syllabus_ingest, "PDF_SECONDS", seconds)
    with pytest.raises(syllabus_ingest.IngestInputError, match="Couldn't read that PDF"):
        syllabus_ingest.extract_pdf_text(data)
    assert f"Unreadable PDF: {why}" in caplog.text


def test_a_damaged_pdf_is_read_or_refused_never_a_crash():
    good, rng, read = make_pdf(["Problem Set 1 due Friday"] * 20), random.Random(5), 0
    for _ in range(300):
        data = bytearray(good)
        for _ in range(rng.choice((1, 3, 10))):
            at = rng.randrange(8, len(data))
            data[at:at + rng.randrange(6)] = rng.choice((b"", b"-1", b"9999999", b"<<", b"/Kids", b"3 0 R", bytes([rng.randrange(256)])))
        try:
            read += bool(syllabus_ingest.extract_pdf_text(bytes(data)))
        except syllabus_ingest.IngestInputError:
            pass
    assert 0 < read < 300


def test_a_long_pdf_is_read_up_to_the_limit_and_a_large_file_not_at_all(monkeypatch):
    monkeypatch.setattr(syllabus_ingest, "MAX_SOURCE_CHARS", 100)
    real, read = PageObject.extract_text, []
    monkeypatch.setattr(PageObject, "extract_text", lambda page: read.append(page) or real(page))
    text = syllabus_ingest.extract_pdf_text(make_pdf(["Problem Set 1 due Friday", "Midterm Exam: Week 3"], pages=50))
    assert len(text) == 100 and text.startswith("Problem Set 1 due Friday\nMidterm Exam: Week 3\nProblem Set 1")
    assert len(read) == 3                                   # of 50: the rest wouldn't fit anyway
    with pytest.raises(syllabus_ingest.IngestInputError, match="larger than 10 MB"):
        syllabus_ingest.extract_pdf_text(b"%PDF-1.4\n" + bytes(syllabus_ingest.MAX_PDF_BYTES))


# --------------------------------------------------------------------------- replies that fit the schema and still make no sense
def normalized(*changes):
    first = REALISTIC["items"][0]
    items = [dict(first, ref=f"t{i}", title=f"Item {i}", **change) if "ref" not in change else dict(first, title=f"Item {i}", **change)
             for i, change in enumerate(changes, 1)]
    reply = syllabus_ingest.SyllabusExtraction.model_validate({"course_name": "Bio", "notes": [], "items": items})
    out = syllabus_ingest.normalize_extraction(reply, ANCHOR, SEMESTER)
    return out["items"], out["warnings"]


def test_a_date_or_time_that_does_not_exist_is_left_out():
    (a, b), warnings = normalized({"due_expression": "as announced in class", "due_date": "2026-02-30", "due_time": "25:99"},
                                  {"due_expression": "when the leaves fall", "due_date": "2026-02-20", "due_time": "9:05"})
    assert (a["due_date"], a["due_time"], a["date_source"]) == (None, None, "none")
    assert (b["due_date"], b["due_time"], b["date_source"]) == ("2026-02-20", "09:05", "model")     # better than nothing
    assert warnings == ["“Item 1” gets no due date, because “as announced in class” isn’t exact enough."]


def test_two_items_with_one_name_and_an_item_that_waits_for_itself():
    items, warnings = normalized({"ref": "hw"}, {"ref": "hw"}, {"ref": "exam", "depends_on": ["hw", "exam"]}, {"ref": "  "})
    assert [(it["ref"], it["depends_on"]) for it in items] == [("hw", []), ("hw_2", []), ("exam", ["hw"]), ("t4", [])]
    assert warnings == []


def test_a_step_is_never_due_after_the_item_it_belongs_to():
    step = {"title": "Outline", "estimated_minutes": 30, "due_date": None}
    (item,), _warnings = normalized({"due_expression": "Jan 30", "due_date": "2026-01-30", "subtasks": [
        dict(step, due_expression="Feb 6"), dict(step, due_expression="Jan 20"), dict(step, due_expression="soon", due_date="2026-02-01")]})
    assert [s["due_date"] for s in item["subtasks"]] == ["2026-01-30", "2026-01-20", "2026-01-30"]


def test_the_strict_schema_rejects_unknown_fields():
    from pydantic import ValidationError
    bad = dict(REALISTIC, items=[dict(REALISTIC["items"][0], surprise="field")])
    with pytest.raises(ValidationError):
        syllabus_ingest.SyllabusExtraction.model_validate(bad)

"""Syllabus ingest without a database (backend/syllabus_ingest.py): normalization of a realistic
Structured Outputs payload (deterministic dates beat a wrong AI date, cycles are broken, unknown
references dropped, warnings explain), the model call's anchor and refusals, and PDF text
extraction."""
import random
import time
from datetime import date

import pytest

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


def test_warnings_name_the_correction_the_cycle_and_the_unknown_item(preview):
    text = " ".join(preview["warnings"])
    assert "corrected AI date 2026-01-17 -> 2026-01-16" in text
    assert "circular dependency" in text and "unknown item 't9'" in text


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
    (make_pdf(content=b"0" * 80_000_000), 8, "LimitReachedError"),                      # 78 KB that unpack to 80 MB
    (make_pdf(content=SHOW * 140_000), 8, "LimitReachedError"),                         # 13 KB with 700,000 operations
    (make_pdf(content=b"[1 1 1 1 1 1 1 1] TJ\n" * 20_000, pages=60), 0.3, "TooSlow"),   # one page 60 times
    (make_pdf(["x"]).replace(b"/Kids [3 0 R ]", b"/Kids [2 0 R ]"), 8, None),           # a page tree that contains itself
])
def test_a_small_hostile_pdf_is_refused_soon(data, seconds, why, monkeypatch, caplog):
    monkeypatch.setattr(syllabus_ingest, "PDF_SECONDS", seconds)
    began = time.thread_time()
    with pytest.raises(syllabus_ingest.IngestInputError, match="Couldn't read that PDF"):
        syllabus_ingest.extract_pdf_text(data)
    assert time.thread_time() - began < 5 and (why is None or f"Unreadable PDF: {why}" in caplog.text)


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


def test_the_strict_schema_rejects_unknown_fields():
    from pydantic import ValidationError
    bad = dict(REALISTIC, items=[dict(REALISTIC["items"][0], surprise="field")])
    with pytest.raises(ValidationError):
        syllabus_ingest.SyllabusExtraction.model_validate(bad)

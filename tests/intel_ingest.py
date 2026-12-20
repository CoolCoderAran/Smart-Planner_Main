"""Syllabix Intelligence v2: syllabus ingest (relative dates, DAG validation, mocked Structured
Outputs with a wrong AI date and a cycle, PDF extraction and upload, apply with prerequisite
closure, single-use proposals) and the dependency endpoint."""
import io
from datetime import date, time
import httpx2 as httpx
import openai
from flask import g
from intel_common import check, summary, raises, client, q, ai_configured, FakeClient, completion, CSRF, jdump
import openai_client
import syllabus_ingest
from task_dag import CycleError, break_cycles, validate_dag
from relative_dates import resolve_relative_date

ANCHOR = date(2026, 1, 14)            # Wednesday
SEMESTER = date(2026, 1, 12)          # Monday, week 1

print("== relative-date resolution")
TABLE = [
    ("due Friday", date(2026, 1, 16)), ("Friday", date(2026, 1, 16)), ("this Friday", date(2026, 1, 16)),
    ("Wednesday", date(2026, 1, 14)), ("next Tuesday", date(2026, 1, 20)), ("next Friday", date(2026, 1, 23)),
    ("tomorrow", date(2026, 1, 15)), ("day after tomorrow", date(2026, 1, 16)), ("Week 3", date(2026, 1, 30)),
    ("Week 3 Monday", date(2026, 1, 26)), ("Monday of week 2", date(2026, 1, 19)), ("end of month", date(2026, 1, 31)),
    ("end of next month", date(2026, 2, 28)), ("end of week", date(2026, 1, 16)), ("in 2 weeks", date(2026, 1, 28)),
    ("in three days", date(2026, 1, 17)), ("Mar 5", date(2026, 3, 5)), ("March 5th, 2026", date(2026, 3, 5)),
    ("5 March", date(2026, 3, 5)), ("2/14", date(2026, 2, 14)), ("Jan 2", date(2027, 1, 2)),
    ("2026-04-01", date(2026, 4, 1)),
]
wrong = [(e, x, getattr(resolve_relative_date(e, ANCHOR, SEMESTER), "date", None)) for e, x in TABLE
         if getattr(resolve_relative_date(e, ANCHOR, SEMESTER), "date", None) != x]
check(f"all {len(TABLE)} phrases resolve deterministically", not wrong, wrong)
r = resolve_relative_date("due Friday at 11:59pm", ANCHOR, SEMESTER)
check("time extracted", r.date == date(2026, 1, 16) and r.time == time(23, 59)
      and resolve_relative_date("Mar 5 by noon", ANCHOR, SEMESTER).time == time(12, 0))
check("'Week 3' needs a semester start; nonsense and Feb 30 don't resolve",
      resolve_relative_date("Week 3", ANCHOR, None) is None
      and resolve_relative_date("whenever you like", ANCHOR, SEMESTER) is None
      and resolve_relative_date("Feb 30", ANCHOR, SEMESTER) is None)

print("== DAG validation and cycle breaking")
check("topological order", validate_dag(["a", "b", "c"], [("b", "a"), ("c", "b")]) == ["a", "b", "c"])
try:
    validate_dag(["a", "b", "c"], [("b", "a"), ("c", "b"), ("a", "c")]); cycle = None
except CycleError as exc:
    cycle = set(exc.cycle)
check("cycle detected and reported", cycle == {"a", "b", "c"})
kept, dropped = break_cycles(["a", "b", "c"], [("b", "a"), ("c", "b"), ("a", "c"), ("a", "zz"), ("b", "b")])
check("break_cycles leaves a DAG and explains each dropped edge",
      validate_dag(["a", "b", "c"], kept) is not None and sorted(d["reason"] for d in dropped) == ["cycle", "self_loop", "unknown_reference"])

# Realistic structured-output payload, including a wrong AI date and a cycle.
REALISTIC = {
    "course_name": "PSYC 101 — Intro to Psychology",
    "notes": ["Quiz dates may shift; check Canvas."],
    "items": [
        {"ref": "t1", "title": "Problem Set 1", "kind": "assignment", "due_expression": "due Friday",
         "due_date": "2026-01-17", "due_time": None, "estimated_minutes": 120, "priority_hint": "medium",
         "difficulty": 2, "depends_on": [], "subtasks": []},
        {"ref": "t2", "title": "Read Chapters 1-3", "kind": "reading", "due_expression": "next Tuesday",
         "due_date": "2026-01-20", "due_time": None, "estimated_minutes": 180, "priority_hint": "low",
         "difficulty": 1, "depends_on": [], "subtasks": []},
        {"ref": "t3", "title": "Midterm Exam", "kind": "exam", "due_expression": "Week 3", "due_date": None,
         "due_time": "10:00", "estimated_minutes": 360, "priority_hint": "high", "difficulty": 3, "depends_on": ["t1", "t2"],
         "subtasks": [{"title": "Make flashcards", "estimated_minutes": 60, "due_expression": "Week 3 Monday", "due_date": None},
                      {"title": "Practice exam", "estimated_minutes": 90, "due_expression": None, "due_date": None}]},
        {"ref": "t4", "title": "Research Paper Proposal", "kind": "project", "due_expression": "end of month",
         "due_date": "2026-01-31", "due_time": None, "estimated_minutes": 150, "priority_hint": "medium",
         "difficulty": 2, "depends_on": ["t5"], "subtasks": []},
        {"ref": "t5", "title": "Final Paper", "kind": "project", "due_expression": "Mar 5 at 11:59pm",
         "due_date": "2026-03-05", "due_time": None, "estimated_minutes": 900, "priority_hint": "high",
         "difficulty": 3, "depends_on": ["t4", "t9"],
         "subtasks": [{"title": "Outline", "estimated_minutes": 90, "due_expression": "Feb 13", "due_date": "2026-02-13"},
                      {"title": "Draft", "estimated_minutes": 300, "due_expression": "Feb 27", "due_date": "2026-02-27"}]},
    ],
}
PARSED = syllabus_ingest.SyllabusExtraction.model_validate(REALISTIC)

print("== normalization: deterministic dates win, cycles broken, warnings explain")
preview = syllabus_ingest.normalize_extraction(PARSED, ANCHOR, SEMESTER)
items = {it["ref"]: it for it in preview["items"]}
check("wrong AI date corrected by the rule", items["t1"]["due_date"] == "2026-01-16"
      and items["t1"]["date_source"] == "rule:upcoming_weekday")
check("Week 3 + stated time; subtasks resolve or inherit",
      items["t3"]["due_date"] == "2026-01-30" and items["t3"]["due_time"] == "10:00"
      and items["t3"]["subtasks"][0]["due_date"] == "2026-01-26" and items["t3"]["subtasks"][1]["due_date"] == "2026-01-30")
check("other dates and priorities", items["t2"]["due_date"] == "2026-01-20" and items["t4"]["due_date"] == "2026-01-31"
      and items["t5"]["due_date"] == "2026-03-05" and items["t5"]["due_time"] == "23:59"
      and items["t3"]["priority"] == 1 and items["t2"]["priority"] == 3)
edges = [(it["ref"], d) for it in preview["items"] for d in it["depends_on"]]
check("result is a DAG; t4<->t5 cycle broken; unknown t9 dropped",
      preview["dag_valid"] is True and validate_dag(list(items), edges) is not None
      and ("t3", "t1") in edges and ("t3", "t2") in edges
      and not (("t4", "t5") in edges and ("t5", "t4") in edges) and "t9" not in items["t5"]["depends_on"])
text = " ".join(preview["warnings"])
check("warnings name the correction, the cycle and the unknown item",
      "corrected AI date 2026-01-17 -> 2026-01-16" in text and "circular dependency" in text and "unknown item 't9'" in text)

print("== the model call carries the anchor; refusals surface")
fake = FakeClient(parse_result=completion(parsed=PARSED))
with ai_configured():
    result = syllabus_ingest.extract_with_ai("Syllabus text " * 5, ANCHOR, "America/Chicago", SEMESTER, fake)
    system = fake.calls[0]["messages"][0]["content"]
    check("parsed result returned via SyllabusExtraction", result.parsed.course_name.startswith("PSYC")
          and fake.calls[0]["response_format"] is syllabus_ingest.SyllabusExtraction)
    check("anchor injected (date, weekday, timezone, semester start)",
          "current_date: 2026-01-14 (Wednesday)" in system and "timezone: America/Chicago" in system
          and "semester_start_date: 2026-01-12" in system)
    check("refusal raises AIRefusal", raises(openai_client.AIRefusal, syllabus_ingest.extract_with_ai, "Syllabus text " * 5,
          ANCHOR, "UTC", SEMESTER, FakeClient(parse_result=completion(refusal="I can't help with that."))))

def make_pdf(lines):
    """A tiny valid single-page PDF with real extractable text."""
    esc = lambda s: s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = "BT /F1 12 Tf 72 720 Td 16 TL " + " ".join(f"({esc(l)}) Tj T*" for l in lines) + " ET"
    objects = ["<< /Type /Catalog /Pages 2 0 R >>", "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
               "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
               f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream", "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out = io.BytesIO(); out.write(b"%PDF-1.4\n"); offsets = []
    for i, body in enumerate(objects, start=1):
        offsets.append(out.tell()); out.write(f"{i} 0 obj\n{body}\nendobj\n".encode("latin-1"))
    xref = out.tell()
    out.write(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode())
    for off in offsets: out.write(f"{off:010d} 00000 n \n".encode())
    out.write(f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return out.getvalue()

print("== PDF extraction")
pdf_text = syllabus_ingest.extract_pdf_text(make_pdf(["PSYC 101 Syllabus", "Problem Set 1 due Friday", "Midterm Exam: Week 3"]))
check("text extracted from a real PDF", "Problem Set 1 due Friday" in pdf_text and "Midterm Exam" in pdf_text)
check("non-PDF and empty uploads rejected cleanly",
      raises(syllabus_ingest.IngestInputError, syllabus_ingest.extract_pdf_text, b"not a pdf at all")
      and raises(syllabus_ingest.IngestInputError, syllabus_ingest.extract_pdf_text, b""))

def prefs_semester(c):
    return c.get("/api/intelligence/preferences").get_json()["preferences"]["semester_start_date"]

print("== endpoint: not configured, failures don't change preferences")
c = client()
r = c.post("/api/intelligence/ingest", json={"text": "Problem set 1 due Friday. Midterm in Week 3.",
                                             "semester_start_date": "2026-01-12"})
check("503 AI_NOT_CONFIGURED", r.status_code == 503 and r.get_json()["code"] == "AI_NOT_CONFIGURED")
check("...and the semester start was NOT saved", prefs_semester(c) is None)
timeout = openai.APITimeoutError(request=httpx.Request("POST", "https://api.openai.com/v1/chat/completions"))
with ai_configured(FakeClient(parse_error=timeout)):
    r = c.post("/api/intelligence/ingest", json={"text": "Problem set 1 due Friday. Midterm in Week 3.",
                                                 "semester_start_date": "2026-01-12"})
check("model timeout -> 504 AI_TIMEOUT", r.status_code == 504 and r.get_json()["code"] == "AI_TIMEOUT")
check("...and the semester start still NOT saved", prefs_semester(c) is None)

print("== endpoint: PDF upload -> preview -> apply (prerequisites pulled in)")
held = []
fake = FakeClient(parse_result=completion(parsed=PARSED), on_call=lambda: held.append("db" in g))
with ai_configured(fake):
    r = c.raw.post("/api/intelligence/ingest",
                   data={"file": (io.BytesIO(make_pdf(["PSYC 101", "Problem Set 1 due Friday", "Midterm Week 3", "Final paper Mar 5"])),
                                  "syllabus.pdf"), "semester_start_date": "2026-01-12"},
                   headers={"X-CSRF-Token": CSRF}, content_type="multipart/form-data")
body = r.get_json()
check("preview 200 with 5 items", r.status_code == 200 and body["proposal_id"] and len(body["items"]) == 5, jdump(body))
check("PDF text reached the model", "Problem Set 1 due Friday" in fake.calls[0]["messages"][1]["content"])
check("no pooled DB connection held during the model call", held == [False], held)
check("semester start saved once the import worked", prefs_semester(c) == "2026-01-12")
check("ingest metric written", q("SELECT endpoint, status, total_tokens FROM ai_request_metrics WHERE user_id = %s ORDER BY id",
                                 c.user_id)[-1] == {"endpoint": "ingest", "status": "ok", "total_tokens": 200})
r = c.post("/api/intelligence/ingest/apply", json={"proposal_id": body["proposal_id"], "refs": ["t3"]})
applied = r.get_json()
check("apply 201: exam plus its prerequisites", r.status_code == 201 and set(applied["task_ids"]) == {"t1", "t2", "t3"}
      and applied["dependencies"] == 2, jdump(applied))
tasks = q("SELECT title, origin FROM planner_tasks WHERE user_id = %s", c.user_id)
check("tasks and subtasks created with origin='syllabus'",
      {t["title"] for t in tasks} >= {"Problem Set 1", "Read Chapters 1-3", "Midterm Exam", "Make flashcards"}
      and all(t["origin"] == "syllabus" for t in tasks))
ids = applied["task_ids"]
deps = {(d["task_id"], d["depends_on_task_id"]) for d in q("SELECT task_id, depends_on_task_id FROM task_dependencies WHERE user_id = %s", c.user_id)}
check("dependency edges written", deps == {(ids["t3"], ids["t1"]), (ids["t3"], ids["t2"])})
check("a proposal applies only once", c.post("/api/intelligence/ingest/apply", json={"proposal_id": body["proposal_id"]}).status_code == 409)

print("== dependency endpoint rejects cycles")
c = client()
a = c.post("/planner/add", json={"title": "A"}).get_json()["task"]["id"]
b = c.post("/planner/add", json={"title": "B"}).get_json()["task"]["id"]
check("B depends on A", c.post(f"/api/intelligence/tasks/{b}/dependencies", json={"depends_on": [a]}).status_code == 200)
r = c.post(f"/api/intelligence/tasks/{a}/dependencies", json={"depends_on": [b]})
check("A depends on B -> 400 CYCLE_DETECTED", r.status_code == 400 and r.get_json()["code"] == "CYCLE_DETECTED")

summary()

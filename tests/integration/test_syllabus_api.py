"""Syllabus import over HTTP + PostgreSQL: graceful 503/504 that never changes preferences, PDF
upload -> preview -> apply (prerequisites pulled in, origin='syllabus', dependency edges),
single-use proposals, no pooled connection held during the model call, and the dependency
endpoint's cycle check."""
import io

from flask import g

import syllabus_ingest
from support.documents import make_pdf
from support.fakes import completion, openai_error
from support.samples import SYLLABUS_EXTRACTION as REALISTIC


def semester(c):
    return c.get("/api/intelligence/preferences").get_json()["preferences"]["semester_start_date"]


BODY = {"text": "Problem set 1 due Friday. Midterm in Week 3.", "semester_start_date": "2026-01-12"}


def test_without_a_key_import_is_503_and_saves_nothing(client):
    r = client.post("/api/intelligence/ingest", json=BODY)
    assert r.status_code == 503 and r.get_json()["code"] == "AI_NOT_CONFIGURED"
    assert semester(client) is None


def test_a_model_timeout_is_504_and_saves_nothing(client, use_ai):
    use_ai(openai_error("timeout"))
    r = client.post("/api/intelligence/ingest", json=BODY)
    assert r.status_code == 504 and r.get_json()["code"] == "AI_TIMEOUT"
    assert semester(client) is None


def test_pdf_upload_preview_then_apply_with_prerequisites(client, use_ai, sql):
    parsed = syllabus_ingest.SyllabusExtraction.model_validate(REALISTIC)
    held = []
    fake = use_ai(completion(parsed=parsed), on_call=lambda: held.append("db" in g))
    pdf = make_pdf(["PSYC 101", "Problem Set 1 due Friday", "Midterm Week 3", "Final paper Mar 5"])
    r = client.raw.post("/api/intelligence/ingest", data={"file": (io.BytesIO(pdf), "syllabus.pdf"),
                                                          "semester_start_date": "2026-01-12"},
                        headers={"X-CSRF-Token": client.csrf}, content_type="multipart/form-data")
    body = r.get_json()
    assert r.status_code == 200 and body["proposal_id"] and len(body["items"]) == 5
    assert "Problem Set 1 due Friday" in fake.calls[0]["messages"][1]["content"]      # the PDF text reached the model
    assert held == [False]                                                            # no pooled connection held
    assert semester(client) == "2026-01-12"                                           # saved once the import worked
    assert sql("SELECT endpoint, status, total_tokens FROM ai_request_metrics WHERE user_id = %s ORDER BY id",
               client.user_id)[-1] == {"endpoint": "ingest", "status": "ok", "total_tokens": 200}

    r = client.post("/api/intelligence/ingest/apply", json={"proposal_id": body["proposal_id"], "refs": ["t1", "t2", "t3"]})
    applied = r.get_json()
    assert r.status_code == 201 and set(applied["task_ids"]) == {"t1", "t2", "t3"} and applied["dependencies"] == 2
    tasks = sql("SELECT title, origin FROM planner_tasks WHERE user_id = %s", client.user_id)
    assert {t["title"] for t in tasks} >= {"Problem Set 1", "Read Chapters 1-3", "Midterm Exam", "Make flashcards"}
    assert all(t["origin"] == "syllabus" for t in tasks)
    ids = applied["task_ids"]
    deps = {(d["task_id"], d["depends_on_task_id"])
            for d in sql("SELECT task_id, depends_on_task_id FROM task_dependencies WHERE user_id = %s", client.user_id)}
    assert deps == {(ids["t3"], ids["t1"]), (ids["t3"], ids["t2"])}
    again = client.post("/api/intelligence/ingest/apply", json={"proposal_id": body["proposal_id"]})
    assert again.status_code == 409                                                    # a proposal applies once


def test_only_what_was_ticked_is_added(client, use_ai, sql):
    """What the ticked items build on used to be added as well, also if it was unticked because it is done."""
    use_ai(completion(parsed=syllabus_ingest.SyllabusExtraction.model_validate(REALISTIC)))
    preview = client.post("/api/intelligence/ingest", json={"text": "PSYC 101. The midterm is in week 3."}).get_json()
    applied = client.post("/api/intelligence/ingest/apply", json={"proposal_id": preview["proposal_id"], "refs": ["t3"]}).get_json()
    assert set(applied["task_ids"]) == {"t3"} and applied["dependencies"] == 0
    assert applied["summary"] == "Imported 1 task with 2 steps from a syllabus (PSYC 101 — Intro to Psychology)"
    assert sql.scalar("SELECT COUNT(*) FROM planner_tasks WHERE user_id = %s", client.user_id) == 3


def test_a_proposal_belongs_to_its_owner(make_client, use_ai):
    owner, other = make_client(), make_client()
    use_ai(completion(parsed=syllabus_ingest.SyllabusExtraction.model_validate(REALISTIC)))
    pid = owner.post("/api/intelligence/ingest", json=BODY).get_json()["proposal_id"]
    assert other.post("/api/intelligence/ingest/apply", json={"proposal_id": pid}).status_code == 404


def test_empty_and_non_pdf_uploads_are_400(client, use_ai):
    use_ai(completion(parsed=syllabus_ingest.SyllabusExtraction.model_validate(REALISTIC)))
    for data in ({"text": "   "}, {}):
        assert client.post("/api/intelligence/ingest", json=data).status_code == 400
    r = client.raw.post("/api/intelligence/ingest", data={"file": (io.BytesIO(b"not a pdf"), "x.pdf")},
                        headers={"X-CSRF-Token": client.csrf}, content_type="multipart/form-data")
    assert r.status_code == 400


def test_the_dependency_endpoint_rejects_cycles(client):
    a = client.post("/planner/add", json={"title": "A"}).get_json()["task"]["id"]
    b = client.post("/planner/add", json={"title": "B"}).get_json()["task"]["id"]
    assert client.post(f"/api/intelligence/tasks/{b}/dependencies", json={"depends_on": [a]}).status_code == 200
    r = client.post(f"/api/intelligence/tasks/{a}/dependencies", json={"depends_on": [b]})
    assert r.status_code == 400 and r.get_json()["code"] == "CYCLE_DETECTED"
    r = client.post(f"/api/intelligence/tasks/{a}/dependencies", json={"depends_on": [a]})
    assert r.status_code == 400


def test_dependencies_only_ever_join_two_of_my_own_live_tasks(client, make_client, sql):
    def add(c, title):
        return c.post("/planner/add", json={"title": title}).get_json()["task"]["id"]
    essay, reading, gone, theirs = add(client, "Essay"), add(client, "Reading"), add(client, "Gone"), add(make_client(), "Theirs")
    client.post(f"/planner/delete/{gone}")
    url = f"/api/intelligence/tasks/{essay}/dependencies"
    assert client.post(url, json={"depends_on": [reading, reading, str(reading)]}).get_json()["depends_on"] == [reading]
    for bad, status, code in [([theirs], 404, "TASK_NOT_FOUND"), ([gone], 404, "TASK_NOT_FOUND"), ([reading, 2_000_000_000], 404, "TASK_NOT_FOUND"),
                              ([essay], 400, "CYCLE_DETECTED"), (["the reading"], 400, "VALIDATION_ERROR"), (reading, 400, "VALIDATION_ERROR"),
                              ({"id": reading}, 400, "VALIDATION_ERROR"), ([None], 400, "VALIDATION_ERROR")]:
        r = client.post(url, json={"depends_on": bad})
        assert (r.status_code, r.get_json()["code"]) == (status, code), bad
    assert [d["title"] for d in client.get(url).get_json()["depends_on"]] == ["Reading"]    # every refusal left it alone
    assert client.post(url, json={"depends_on": []}).status_code == 200 and client.get(url).get_json()["depends_on"] == []

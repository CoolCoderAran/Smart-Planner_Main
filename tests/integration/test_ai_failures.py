"""What every AI feature does when the model lets it down: Structured Outputs that time out, are
cut off, break the schema or come back empty never write anything half-finished, always answer
with a clean code, and leave the student a fallback. Also streaming failures and hang-ups, the AI
quotas, and turning an AI schedule into calendar events. (Chat's own happy paths and SDK error
codes are in test_ai_chat.py.)"""
import json
from datetime import datetime, timedelta, timezone

import pytest

import ai
import rules_api
import syllabus_ingest
from support.fakes import FakeOpenAI, completion, delta, openai_error, parse_sse
from support.samples import RULES, SYLLABUS_EXTRACTION

INGEST = {"text": "Problem set 1 due Friday. Midterm in Week 3.", "semester_start_date": "2026-01-12"}
SURFACES = {      # feature -> (endpoint, body, its name in ai_request_metrics)
    "chat": ("/api/ai/chat", {"query": "Plan my week"}, "chat"),
    "quick add": ("/planner/parse/ai", {"text": "physics lab draft tomorrow p1"}, "planner_parse"),
    "syllabus": ("/api/intelligence/ingest", INGEST, "ingest"),
    "rules": ("/api/rules/compile", {"text": "No math after 7 PM", "save": True}, "rules_compile"),
}


def wrong_schema(response_format, **_kw):
    """What the SDK does when the model's JSON doesn't fit the schema: pydantic raises."""
    return response_format.model_validate({"surprise": "not in the schema"})


FAILURES = {      # what goes wrong -> (use_ai arguments, HTTP status, error code)
    "timeout": (lambda: ((openai_error("timeout"),), {}), 504, "AI_TIMEOUT"),
    "cut off": (lambda: ((openai_error("truncated"),), {}), 502, "AI_TRUNCATED"),
    "not JSON": (lambda: ((openai_error("invalid_json"),), {}), 502, "AI_ERROR"),
    "wrong schema": (lambda: ((), {"parse_fn": wrong_schema}), 502, "AI_ERROR"),
    "empty": (lambda: ((completion(parsed=None),), {}), 502, "AI_EMPTY"),
    "provider busy": (lambda: ((openai_error("rate_limit"),), {}), 429, "AI_RATE_LIMITED"),
}


@pytest.fixture
def written(sql):
    """Everything an AI feature could have written for a student, apart from the conversation."""
    tables = ("planner_tasks", "events", "symbolic_rules", "ai_proposals", "ai_revisions")
    return lambda uid: {t: sql.scalar(f"SELECT COUNT(*) FROM {t} WHERE user_id = %s", uid) for t in tables}


@pytest.mark.parametrize("failure", FAILURES)
@pytest.mark.parametrize("surface", SURFACES)
def test_a_model_failure_is_a_clean_error_that_writes_nothing(client, use_ai, sql, written, surface, failure):
    url, body, endpoint = SURFACES[surface]
    install, status, code = FAILURES[failure]
    replies, options = install()
    use_ai(*replies, **options)
    before = written(client.user_id)
    r = client.post(url, json=body)
    assert (r.status_code, r.get_json()["code"]) == (status, code)
    text = r.get_data(as_text=True)
    assert not any(leak in text for leak in ("Traceback", "sk-", "surprise", "validation error"))
    assert written(client.user_id) == before
    assert sql.one("SELECT status, error_code FROM ai_request_metrics WHERE user_id = %s AND endpoint = %s",
                   client.user_id, endpoint) == {"status": "error", "error_code": code}
    if surface == "quick add":                                   # the student still gets the offline parse
        assert r.get_json()["parsed"]["title"] == "physics lab draft" and r.get_json()["source"] == "local"


@pytest.mark.parametrize("surface", ["syllabus", "rules"])
def test_a_refusal_is_shown_and_writes_nothing(client, use_ai, written, surface):
    url, body, _ = SURFACES[surface]
    use_ai(completion(refusal="I can't help with that."))
    before = written(client.user_id)
    r = client.post(url, json=body)
    assert r.status_code == 422 and r.get_json()["code"] == "AI_REFUSED" and r.get_json()["error"] == "I can't help with that."
    assert written(client.user_id) == before


# --------------------------------------------------------------------------- quotas: checked before the model is called
@pytest.mark.parametrize("surface", SURFACES)
def test_every_ai_feature_shares_the_daily_quota(client, use_ai, sql, surface):
    # Dated a little ahead, so a midnight between these two statements can't reset the count.
    sql("INSERT INTO ai_request_log (user_id, requested_at) SELECT %s, %s FROM generate_series(1, %s)", client.user_id,
        (datetime.now(timezone.utc) + timedelta(minutes=10)).replace(tzinfo=None), ai.MAX_DAILY_REQUESTS)
    fake = use_ai(completion(refusal="never asked"))
    r = client.post(SURFACES[surface][0], json=SURFACES[surface][1])
    assert r.status_code == 429 and r.get_json()["code"] == "RATE_LIMITED" and "used your 50 AI requests" in r.get_json()["error"]
    assert fake.calls == []


def test_a_bad_semester_date_is_refused_before_spending_a_request(client, use_ai, sql):
    fake = use_ai(completion(parsed=syllabus_ingest.SyllabusExtraction.model_validate(SYLLABUS_EXTRACTION)))
    r = client.post("/api/intelligence/ingest", json={**INGEST, "semester_start_date": "next fall"})
    assert r.status_code == 400 and r.get_json()["code"] == "VALIDATION_ERROR" and fake.calls == []
    assert sql.scalar("SELECT COUNT(*) FROM ai_request_log WHERE user_id = %s", client.user_id) == 0


# --------------------------------------------------------------------------- streaming
def stream(c, **body):
    return parse_sse(c.post("/api/ai/chat/stream", json={"query": "Plan my week", **body}).get_data(as_text=True))


def last_message(c, thread_id):
    return c.get(f"/api/ai/threads/{thread_id}/messages").get_json()["messages"][-1]


@pytest.mark.parametrize("events, final, code", [
    ([openai_error("timeout")], None, "AI_TIMEOUT"), ([openai_error("truncated")], None, "AI_TRUNCATED"),
    ([openai_error("rate_limit")], None, "AI_RATE_LIMITED"), ([openai_error("invalid_json")], None, "AI_ERROR"),
    ([delta("")], completion(parsed=None), "AI_EMPTY"), ([], None, "AI_EMPTY"),
], ids=["timeout", "truncated", "busy", "invalid-json", "empty-final", "nothing-at-all"])
def test_a_stream_that_fails_before_any_text_ends_with_a_stored_error(client, use_ai, sql, events, final, code):
    use_ai(stream_events=events, stream_final=final)
    sse = stream(client)
    assert [k for k, _ in sse] == ["meta", "error"] and sse[-1][1]["code"] == code and sse[-1][1]["partial_text"] == ""
    last = last_message(client, sse[0][1]["thread_id"])
    assert last["role"] == "assistant" and last["status"] == "error" and last["content"] == sse[-1][1]["error"]
    assert sql.one("SELECT status, error_code FROM ai_request_metrics WHERE user_id = %s",
                   client.user_id) == {"status": "error", "error_code": code}


def test_stopping_a_reply_half_way_keeps_the_text_that_had_arrived(client, use_ai):
    use_ai(stream_events=[delta('{"message": "Start with'), delta(" the essay."), delta(" Then")], stream_final=completion(parsed=None))
    response = client.post("/api/ai/chat/stream", json={"query": "Plan my week"}, buffered=False)
    chunks = iter(response.response)
    thread_id = json.loads(next(chunks).decode().split("data: ", 1)[1])["thread_id"]
    next(chunks), next(chunks)                                   # both deltas reach the page ...
    response.close()                                             # ... and the student presses Stop
    last = last_message(client, thread_id)
    assert last["status"] == "partial" and last["content"] == "Start with the essay."
    fake = use_ai(stream_events=[], stream_final=completion(refusal="no"))
    stream(client, thread_id=thread_id)
    assert {"role": "assistant", "content": last["content"]} in fake.calls[0]["messages"]     # the next turn builds on it


def test_a_broken_client_library_is_an_error_message_not_a_crash(client, monkeypatch, caplog):
    def broken(**_kw):
        raise TypeError("unexpected keyword argument 'proxies'")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-key")
    monkeypatch.setattr("openai.OpenAI", broken)
    r = client.post("/api/ai/chat", json={"query": "Plan my week"})
    assert r.status_code == 500 and r.get_json()["code"] == "AI_ERROR" and "proxies" not in r.get_data(as_text=True)
    sse = stream(client)
    assert sse[-1][0] == "error" and sse[-1][1]["code"] == "AI_ERROR" and "proxies" not in json.dumps(sse)
    assert "AI request failed" in caplog.text and "Terra stream failed" in caplog.text        # but it is logged


# --------------------------------------------------------------------------- natural language -> Lisp rules
LATE_MATH = rules_api.RuleDraft(name="no-late-math", kind="hard", summary="No math after 7 PM.", lisp_code=RULES["no_late_math"])
BROKEN = rules_api.RuleDraft(name="broken", kind="hard", summary="?", lisp_code="(defrule broken :hard (slot) (exam-ok slot))")


def drafts(*rules):
    return completion(parsed=rules_api.RuleCompileReply(rules=list(rules), unsupported=[]), usage=(100, 50))


def test_when_the_repair_call_fails_the_good_drafts_are_still_saved(client, use_ai, sql):
    fake = use_ai(fake=FakeOpenAI(drafts(LATE_MATH, BROKEN), openai_error("timeout")))
    body = client.post("/api/rules/compile", json={"text": "No math after 7 PM", "save": True}).get_json()
    assert len(fake.calls) == 2 and [r["valid"] for r in body["rules"]] == [True, False] and body["saved"] == 1
    assert "exam-ok" in body["rules"][1]["error"]
    assert [r["name"] for r in sql("SELECT name FROM symbolic_rules WHERE user_id = %s", client.user_id)] == ["no-late-math"]


def test_a_draft_that_clashes_with_a_saved_rule_or_the_limit_says_so_and_is_not_saved(client, use_ai, sql):
    use_ai(drafts(LATE_MATH))
    assert client.post("/api/rules/compile", json={"text": "No math after 7 PM", "save": True}).get_json()["saved"] == 1
    again = client.post("/api/rules/compile", json={"text": "No math after 7 PM", "save": True}).get_json()
    assert again["saved"] == 0 and again["rules"][0]["save_error"] == "you already have a rule named no-late-math"
    sql("""INSERT INTO symbolic_rules (user_id, name, kind, lisp_code) SELECT %s, 'filler-' || n, 'hard', '-'
             FROM generate_series(2, %s) n""", client.user_id, rules_api.MAX_RULES_PER_USER)
    use_ai(drafts(rules_api.RuleDraft(name="open", kind="hard", summary="", lisp_code=RULES["anything_goes"])))
    full = client.post("/api/rules/compile", json={"text": "Anything goes", "save": True}).get_json()
    assert full["saved"] == 0 and "rule limit (25) reached" in full["rules"][0]["save_error"]
    assert sql.scalar("SELECT COUNT(*) FROM symbolic_rules WHERE user_id = %s", client.user_id) == rules_api.MAX_RULES_PER_USER


# --------------------------------------------------------------------------- an AI schedule becomes calendar events
def block(start="09:00", end="10:30", **kw):
    return {"task_id": None, "title": "Essay", "date": "2030-01-07", "start_time": start, "end_time": end, **kw}


def test_applying_an_ai_schedule_adds_undoable_events_in_the_students_timezone(make_client, seed, sql):
    c = make_client(tz="America/New_York")
    task_id = seed.task(c.user_id, "Essay")
    r = c.post("/api/calendar/apply-schedule", json={"blocks": [block(task_id=task_id), block("13:00", "14:00", task_id="the essay")]})
    body = r.get_json()
    assert r.status_code == 201 and len(body["event_ids"]) == 2
    rows = sql("SELECT start_time, end_time, planner_task_id, source, is_deleted FROM events WHERE id = ANY(%s) ORDER BY id",
               body["event_ids"])
    assert rows[0] == {"start_time": "2030-01-07 14:00:00", "end_time": "2030-01-07 15:30:00", "planner_task_id": task_id,
                       "source": "ai", "is_deleted": 0}                                       # EST is UTC-5
    assert rows[1]["planner_task_id"] is None                                                  # no such task: a block of its own
    assert c.post(f"/api/intelligence/revisions/{body['revision_id']}/undo", json={}).status_code == 200
    assert sql.scalar("SELECT COUNT(*) FROM events WHERE user_id = %s AND is_deleted = 0", c.user_id) == 0


@pytest.mark.parametrize("blocks, code", [
    ([], "EMPTY_SCHEDULE"), (None, "EMPTY_SCHEDULE"), ("09:00-10:00", "VALIDATION_ERROR"),
    ([block(), block("10:00", "11:00")], "VALIDATION_ERROR"),                                 # overlap
    ([block("11:00", "10:00")], "VALIDATION_ERROR"), ([block(date="2030-02-30")], "VALIDATION_ERROR"),
])
def test_an_unusable_ai_schedule_adds_nothing(client, written, blocks, code):
    r = client.post("/api/calendar/apply-schedule", json={"blocks": blocks})
    assert r.status_code == 400 and r.get_json()["code"] == code
    assert not any(written(client.user_id).values())

"""Syllabix Intelligence v2: Terra chat (not-configured state, persistence across devices,
privacy, refusals, timeouts, SSE streaming, legacy import, strict schema) and the connection
handling around model calls (no pooled connection is held while the model works; metrics are
written at teardown on the request's own connection)."""
import json
import httpx2 as httpx
import openai
from flask import g
from intel_common import (check, summary, client, Client, one, q, ai_configured, FakeClient, completion,
                          delta, refusal_delta, jdump)
import ai

def reply(message="Block 2 hours Thursday for the essay.", task_id=None):
    return ai.TerraReply(message=message, suggested_actions=["Break the essay into steps"], proposed_tasks=None,
                         proposed_schedule=[ai.ScheduleBlock(task_id=task_id, title="Essay", date="2030-01-03",
                                                             start_time="16:00", end_time="18:00")])

def parse_sse(body):
    events = []
    for chunk in body.strip().split("\n\n"):
        lines = dict(line.split(": ", 1) for line in chunk.splitlines() if ": " in line)
        events.append((lines["event"], json.loads(lines["data"])))
    return events

def messages(c, thread_id):
    return c.get(f"/api/ai/threads/{thread_id}/messages").get_json()["messages"]


print("== not configured: clear 503, no quota spent, no thread created")
c = client()
status = c.get("/api/ai/status").get_json()
check("status says not configured and names OPENAI_API_KEY", status["configured"] is False and "OPENAI_API_KEY" in status["message"])
before = one("SELECT COUNT(*) AS n FROM ai_request_log WHERE user_id = %s", c.user_id)["n"]
r = c.post("/api/ai/chat", json={"query": "Plan my week"})
check("chat -> 503 AI_NOT_CONFIGURED", r.status_code == 503 and r.get_json()["code"] == "AI_NOT_CONFIGURED"
      and r.get_json()["ai_configured"] is False)
check("stream -> 503", c.post("/api/ai/chat/stream", json={"query": "Plan my week"}).status_code == 503)
check("intelligence status reports ai_configured false", c.get("/api/intelligence/status").get_json()["ai_configured"] is False)
check("rate-limit quota untouched", one("SELECT COUNT(*) AS n FROM ai_request_log WHERE user_id = %s", c.user_id)["n"] == before)
check("no thread created", c.get("/api/ai/threads").get_json()["threads"] == [])

print("== chat persists history and follows the student across devices")
c = client()
task_id = c.post("/planner/add", json={"title": "Essay", "estimated_minutes": 120}).get_json()["task"]["id"]
held_during_call = []
fake = FakeClient(parse_result=completion(parsed=reply(task_id=task_id)),
                  on_call=lambda: held_during_call.append("db" in g))
with ai_configured(fake):
    r = c.post("/api/ai/chat", json={"query": "When should I write my essay?"})
    body = r.get_json()
    check("chat 200 with the owned task kept in the schedule", r.status_code == 200
          and body["proposed_schedule"][0]["task_id"] == task_id, jdump(body))
    thread_id = body["thread_id"]
    call = fake.calls[0]
    check("Structured Outputs with TerraReply", call["response_format"] is ai.TerraReply)
    check("one system message with the date anchor and the task context",
          [m["role"] for m in call["messages"]].count("system") == 1
          and "CURRENT DATE & TIME ANCHOR" in call["messages"][0]["content"]
          and "USER_TASKS_CONTEXT" in call["messages"][0]["content"] and "Essay" in call["messages"][0]["content"])
    c.post("/api/ai/chat", json={"query": "And the reading?", "thread_id": thread_id})
    check("second turn sends prior history", [m["role"] for m in fake.calls[1]["messages"]]
          == ["system", "user", "assistant", "user"])
check("no pooled DB connection held while the model was working", held_during_call == [False, False], held_during_call)
other = Client(c.user_id)
threads = other.get("/api/ai/threads").get_json()["threads"]
msgs = messages(other, thread_id)
check("another device sees the same thread", threads[0]["id"] == thread_id and threads[0]["message_count"] == 4)
check("...with roles and payload intact", [m["role"] for m in msgs] == ["user", "assistant", "user", "assistant"]
      and msgs[1]["payload"]["proposed_schedule"][0]["title"] == "Essay")
usage = q("SELECT endpoint, status, total_tokens FROM ai_request_metrics WHERE user_id = %s ORDER BY id", c.user_id)
check("metrics written at teardown (one row per turn)", [u["endpoint"] for u in usage] == ["chat", "chat"]
      and usage[0]["status"] == "ok" and usage[0]["total_tokens"] == 200, usage)

print("== privacy")
alice, bob = client(), client()
with ai_configured(FakeClient(parse_result=completion(parsed=reply()))):
    tid = alice.post("/api/ai/chat", json={"query": "Plan my day"}).get_json()["thread_id"]
    check("other users can't read, post to, or delete a thread",
          bob.get(f"/api/ai/threads/{tid}/messages").status_code == 404
          and bob.post("/api/ai/chat", json={"query": "hi", "thread_id": tid}).status_code == 404
          and bob.post(f"/api/ai/threads/{tid}/delete").status_code == 404)
alice_task = alice.post("/planner/add", json={"title": "Secret"}).get_json()["task"]["id"]
with ai_configured(FakeClient(parse_result=completion(parsed=reply(task_id=alice_task)))):
    check("another user's task id is stripped from a proposed schedule",
          bob.post("/api/ai/chat", json={"query": "Schedule it"}).get_json()["proposed_schedule"] == [])

print("== refusals and timeouts")
c = client()
with ai_configured(FakeClient(parse_result=completion(refusal="I can't help with that."))):
    body = c.post("/api/ai/chat", json={"query": "Plan a heist"}).get_json()
check("refusal returned and stored as 'refused'", body["refused"] is True and body["message"] == "I can't help with that."
      and messages(c, body["thread_id"])[-1]["status"] == "refused")
timeout = openai.APITimeoutError(request=httpx.Request("POST", "https://api.openai.com/v1/chat/completions"))
with ai_configured(FakeClient(parse_error=timeout)):
    r = c.post("/api/ai/chat", json={"query": "Plan my week"})
check("timeout -> 504 AI_TIMEOUT, retryable", r.status_code == 504 and r.get_json()["code"] == "AI_TIMEOUT"
      and r.get_json()["retryable"] is True)
check("...stored as an 'error' reply", messages(c, r.get_json()["thread_id"])[-1]["status"] == "error")
check("...and logged as an error metric", q("SELECT status, error_code FROM ai_request_metrics WHERE user_id = %s ORDER BY id", c.user_id)[-1]
      == {"status": "error", "error_code": "AI_TIMEOUT"})

print("== SSE streaming")
c = client()
final = completion(parsed=reply("Study Thursday 4-6pm."))
events = [delta("", None), delta('{"message":"Stu', {"message": "Stu"}), delta("", {"message": "Stu"}),
          delta("dy Thu", {"message": "Study Thu"}), delta('rsday 4-6pm."', {"message": "Study Thursday 4-6pm."}),
          delta(',"suggested_actions":[]', {"message": "Study Thursday 4-6pm.", "suggested_actions": []})]
held = []
with ai_configured(FakeClient(stream_events=events, stream_final=final, on_call=lambda: held.append("db" in g))):
    r = c.post("/api/ai/chat/stream", json={"query": "When do I study?"})
    sse = parse_sse(r.get_data(as_text=True))
kinds = [k for k, _ in sse]
deltas = [d["text"] for k, d in sse if k == "delta"]
check("event-stream with meta first and final last", r.status_code == 200 and r.mimetype == "text/event-stream"
      and kinds[0] == "meta" and kinds[-1] == "final")
check("empty deltas skipped; text reassembles", all(deltas) and "".join(deltas) == "Study Thursday 4-6pm.")
check("final payload validated", sse[-1][1]["proposed_schedule"][0]["start_time"] == "16:00")
check("no pooled DB connection held while tokens streamed", held == [False], held)
last = messages(c, sse[-1][1]["thread_id"])[-1]
check("reply stored complete", last["content"] == "Study Thursday 4-6pm." and last["status"] == "complete")
check("stream metric written after the generator finished",
      q("SELECT endpoint, status FROM ai_request_metrics WHERE user_id = %s", c.user_id) == [{"endpoint": "chat_stream", "status": "ok"}])

with ai_configured(FakeClient(stream_events=[refusal_delta("I can't "), refusal_delta("help.")],
                              stream_final=completion(refusal="I can't help."))):
    sse = parse_sse(c.post("/api/ai/chat/stream", json={"query": "x y z"}).get_data(as_text=True))
check("streamed refusal", [k for k, _ in sse] == ["meta", "refusal", "refusal", "final"] and sse[-1][1]["refused"] is True)
boom = openai.APIConnectionError(request=httpx.Request("POST", "https://api.openai.com"))
with ai_configured(FakeClient(stream_events=[delta('{"message":"Half', {"message": "Half"}), boom], stream_final=None)):
    sse = parse_sse(c.post("/api/ai/chat/stream", json={"query": "plan"}).get_data(as_text=True))
check("mid-stream error event carries the partial text", sse[-1][0] == "error" and sse[-1][1]["code"] == "AI_UNREACHABLE"
      and sse[-1][1]["partial_text"] == "Half")
last = messages(c, sse[0][1]["thread_id"])[-1]
check("partial reply stored", last["status"] == "partial" and last["content"] == "Half")

print("== client disconnects before any text")
c = client()
with ai_configured(FakeClient(stream_events=[delta("", None)] * 3, stream_final=final)):
    resp = c.post("/api/ai/chat/stream", json={"query": "Plan my week"}, buffered=False)
    it = resp.response
    meta = next(iter(it))                        # read only the meta event, then hang up
    tid = json.loads(meta.decode().split("data: ", 1)[1])["thread_id"]
    resp.close()
last = messages(c, tid)[-1]
check("thread doesn't end on an unanswered question", last["role"] == "assistant" and last["status"] == "error", last)

print("== legacy localStorage import")
c = client()
legacy = {"messages": [{"sender": "user", "text": "Old question"},
                       {"sender": "terra", "data": {"message": "Old answer", "suggested_actions": []}},
                       {"sender": "bogus"}]}
r = c.post("/api/ai/threads/import", json=legacy)
check("imports user and Terra turns, skips junk", r.status_code == 200 and r.get_json()["imported"] == 2)
for _ in range(2):
    c.post("/api/ai/threads/import", json=legacy)
r = c.post("/api/ai/threads/import", json=legacy)
check("4th import in a day refused (ALREADY_IMPORTED)", r.status_code == 429 and r.get_json()["code"] == "ALREADY_IMPORTED")
check("...so at most 3 imported threads exist", one("SELECT COUNT(*) AS n FROM chat_threads WHERE user_id = %s", c.user_id)["n"] == 3)
check("empty import rejected", c.post("/api/ai/threads/import", json={"messages": []}).status_code == 400)

print("== strict schema and prompt personalisation")
from openai.lib._parsing._completions import type_to_response_format_param
schema = type_to_response_format_param(ai.TerraReply)["json_schema"]
check("TerraReply schema is strict with every field required", schema["strict"] is True
      and schema["schema"]["additionalProperties"] is False
      and set(schema["schema"]["required"]) == set(schema["schema"]["properties"]))
c = client()
fake = FakeClient(parse_result=completion(parsed=reply()))
c.post("/planner/add", json={"title": "Chem lab writeup tomorrow"})
with ai_configured(fake):
    check("chat 200", c.post("/api/ai/chat", json={"query": "What next?"}).status_code == 200)
system = fake.calls[0]["messages"][0]["content"]
check("system prompt keeps branding, tone and live context", "Syllabix Intelligence" in system and "COACHING TONE" in system
      and "LIVE STUDENT CONTEXT" in system and "Chem lab writeup" in system)

print("== metrics retention")
import ai_metrics
c = client()
with __import__("db").get_pool().connection() as conn:
    conn.execute("""INSERT INTO ai_request_metrics (user_id, endpoint, status)
                    SELECT %s, 'chat', 'ok' FROM generate_series(1, %s)""", (c.user_id, ai_metrics.METRICS_KEEP + 5))
with ai_configured(FakeClient(parse_result=completion(parsed=reply()))):
    c.post("/api/ai/chat", json={"query": "What next?"})
check(f"metrics pruned to the latest {ai_metrics.METRICS_KEEP} per user on write",
      one("SELECT COUNT(*) AS n FROM ai_request_metrics WHERE user_id = %s", c.user_id)["n"] == ai_metrics.METRICS_KEEP)

summary()

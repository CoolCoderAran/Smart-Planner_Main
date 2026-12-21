"""Terra upgrades: (1) one system message + ~1,024-token history budget, (2) 1-5 task proposals,
(3) the Dashboard "Rebalance Week" button's backend path (preview -> apply -> re-rendered schedule).

    cd <repo> && DATABASE_URL=postgresql://sp:sp@localhost/spdb timeout 30 python tests/intel_terra_upgrades.py
Use a THROWAWAY database. The button's browser side is covered by tests/browser/dashboard_rebalance.test.js."""
from datetime import datetime, timedelta, timezone
from intel_common import (check, summary, client, one, q, ai_configured, FakeClient, completion, raises, jdump,
                          add_task)
from pydantic import ValidationError
import ai


def task(title, **kw):
    base = dict(title=title, subject=None, due_date=None, due_time=None, estimated_minutes=None, priority=None)
    base.update(kw)
    return base


def roles(messages):
    return [m["role"] for m in messages]


def history_tokens(messages):
    return sum(ai.estimate_tokens(m["content"]) + ai.MESSAGE_TOKEN_OVERHEAD for m in messages)


# ---------------------------------------------------------------------------
print("== 1. payload: exactly one system message, history within ~1,024 tokens")
long_turns = []
for i in range(30):      # ~300 tokens each -> far over budget
    long_turns.append({"role": "user" if i % 2 == 0 else "assistant", "content": f"turn-{i:02d} " + "x" * 1200})
dirty = ([{"role": "system", "content": "OLD SYSTEM PROMPT"}] + long_turns[:10]
         + [{"role": "system", "content": "DUPLICATED SYSTEM PROMPT"}] + long_turns[10:]
         + [{"role": "tool", "content": "junk"}, {"role": "user", "content": "   "}])
msgs = ai.build_terra_messages("What next?", [{"id": 1, "title": "Essay"}], history=dirty)
history = msgs[1:-1]
check("exactly one system message, and it leads", roles(msgs).count("system") == 1 and msgs[0]["role"] == "system")
check("stored/duplicated system entries never reach the payload",
      not any("SYSTEM PROMPT" in m["content"] for m in msgs[1:]), roles(msgs))
check("history holds only user/assistant turns", set(roles(history)) <= {"user", "assistant"})
check(f"history fits the {ai.HISTORY_TOKEN_BUDGET}-token budget", 0 < history_tokens(history) <= ai.HISTORY_TOKEN_BUDGET,
      history_tokens(history))
check("oldest turns dropped, newest kept in order",
      history[-1]["content"].startswith("turn-29") and not any(m["content"].startswith("turn-00") for m in history)
      and [m["content"][:7] for m in history] == sorted(m["content"][:7] for m in history))
check("the new question is the last message", msgs[-1] == {"role": "user", "content": "What next?"})
check("task context lives inside the single system message",
      'USER_TASKS_CONTEXT' in msgs[0]["content"] and '"Essay"' in msgs[0]["content"])

short = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}]
check("short history passes through untouched", ai.build_terra_messages("q", [], history=short)[1:-1] == short)
huge = [{"role": "user", "content": "old"}, {"role": "assistant", "content": "y" * 20000}]
kept = ai.trim_history(huge)
check("a single over-budget newest turn is cut to fit, never dropped",
      len(kept) == 1 and kept[0]["role"] == "assistant" and history_tokens(kept) <= ai.HISTORY_TOKEN_BUDGET)
check("no history -> [system, user]", roles(ai.build_terra_messages("q", [], history=None)) == ["system", "user"])
check("budget is ~1,024 tokens", ai.HISTORY_TOKEN_BUDGET == 1024 and ai.estimate_tokens("abcd" * 256) == 256)

print("== 1b. end to end: a long stored thread still sends one system message within budget")
c = client()
with ai_configured(FakeClient(parse_result=completion(parsed=ai.TerraReply(
        message="ok", suggested_actions=[], proposed_schedule=[], proposed_tasks=None)))) as fake:
    thread_id = c.post("/api/ai/chat", json={"query": "start"}).get_json()["thread_id"]
    for i in range(12):
        q("DELETE FROM ai_request_log WHERE user_id = %s", c.user_id)   # stay under the 10/min chat limit
        c.post("/api/ai/chat", json={"query": f"q{i:02d} " + "z" * 480, "thread_id": thread_id})
    sent = fake.calls[-1]["messages"]
check("one system message on a long thread", roles(sent).count("system") == 1 and sent[0]["role"] == "system",
      roles(sent))
check("history within budget and the oldest turn dropped",
      history_tokens(sent[1:-1]) <= ai.HISTORY_TOKEN_BUDGET and not any(m["content"] == "start" for m in sent[1:]),
      history_tokens(sent[1:-1]))
check("latest question last, previous turn right before it",
      sent[-1]["content"].startswith("q11") and sent[-2]["role"] == "assistant" and sent[-3]["content"].startswith("q10"))

# ---------------------------------------------------------------------------
print("== 2. multi-task proposals: 1 to 5")
from openai.lib._parsing._completions import type_to_response_format_param
schema = type_to_response_format_param(ai.TerraReply)["json_schema"]["schema"]
array = next(s for s in schema["properties"]["proposed_tasks"]["anyOf"] if s.get("type") == "array")
check("strict schema advertises minItems 1 / maxItems 5", array["minItems"] == 1 and array["maxItems"] == 5)
for n in (1, 3, 5):
    r = ai.TerraReply(message="m", suggested_actions=[], proposed_schedule=[],
                      proposed_tasks=[task(f"T{i}") for i in range(n)])
    check(f"{n} task(s) accepted", len(r.proposed_tasks) == n)
r = ai.TerraReply.model_validate(dict(message="m", suggested_actions=[], proposed_schedule=[],
                                      proposed_tasks=[task(f"T{i}") for i in range(8)]))
check("8 tasks from the model are capped to the first 5", [t.title for t in r.proposed_tasks] == [f"T{i}" for i in range(5)])
check("empty list means no proposal (null)", ai.TerraReply.model_validate(
    dict(message="m", suggested_actions=[], proposed_schedule=[], proposed_tasks=[])).proposed_tasks is None)
check("a malformed task is still rejected by the schema", raises(ValidationError, ai.TerraReply.model_validate,
      dict(message="m", suggested_actions=[], proposed_schedule=[], proposed_tasks=[{"title": "x", "bogus": 1}])))
p = ai._validate_ai_payload({"message": "m", "proposed_tasks": [task(f"T{i}", priority=1) for i in range(7)] + ["junk"]})
check("payload sanitizer caps dict input at 5 and drops null fields",
      len(p["proposed_tasks"]) == 5 and p["proposed_tasks"][0] == {"title": "T0", "priority": 1})
check("legacy single proposed_task still understood",
      ai._validate_ai_payload({"message": "m", "proposed_task": task("Old")})["proposed_tasks"] == [{"title": "Old"}])

c = client()
three = [task("Read ch. 4", due_date="2030-02-01", estimated_minutes=45, priority=1),
         task("Lab report", subject="Chem", estimated_minutes=90), task("Flashcards")]
with ai_configured(FakeClient(parse_result=completion(parsed=ai.TerraReply(
        message="Here are three tasks.", suggested_actions=[], proposed_schedule=[], proposed_tasks=three)))):
    body = c.post("/api/ai/chat", json={"query": "Break down my week"}).get_json()
check("chat returns all three proposed tasks", [t["title"] for t in body["proposed_tasks"]]
      == ["Read ch. 4", "Lab report", "Flashcards"], jdump(body))
stored = q("SELECT payload FROM chat_messages WHERE thread_id = %s AND role = 'assistant'", body["thread_id"])
check("...and they persist with the thread", len(stored[0]["payload"]["proposed_tasks"]) == 3)

r = c.post("/planner/accept-proposal", json={"proposed_tasks": body["proposed_tasks"]})
rows = q("SELECT title, origin FROM planner_tasks WHERE user_id = %s ORDER BY id", c.user_id)
check("accepting together adds all 3 in one request", r.status_code == 201 and len(r.get_json()["task_ids"]) == 3
      and [x["title"] for x in rows] == ["Read ch. 4", "Lab report", "Flashcards"]
      and all(x["origin"] == "ai" for x in rows), r.get_json())
rev = one("SELECT COUNT(*) AS n FROM ai_revision_items WHERE revision_id = %s", r.get_json()["revision_id"])
check("...as one undoable revision covering every task", rev["n"] == 3)
r = c.post("/planner/accept-proposal", json={"proposed_tasks": [task("Solo")]})
check("accepting one individually works", r.status_code == 201 and len(r.get_json()["task_ids"]) == 1)
r = c.post("/planner/accept-proposal", json={"proposed_tasks": [task(f"X{i}") for i in range(6)]})
check("6 tasks rejected (TOO_MANY_TASKS), nothing written", r.status_code == 400
      and r.get_json()["code"] == "TOO_MANY_TASKS"
      and one("SELECT COUNT(*) AS n FROM planner_tasks WHERE user_id = %s AND title LIKE 'X%%'", c.user_id)["n"] == 0)
r = c.post("/planner/accept-proposal", json={"proposed_tasks": [task("Good"), task("   ")]})
check("one invalid task rejects the batch (all-or-nothing)", r.status_code == 400 and r.get_json()["index"] == 1
      and one("SELECT COUNT(*) AS n FROM planner_tasks WHERE user_id = %s AND title = 'Good'", c.user_id)["n"] == 0)
check("empty list rejected", c.post("/planner/accept-proposal", json={"proposed_tasks": []}).status_code == 400)
r = c.post("/api/ai/accept_task", json={"proposed_task": task("Legacy shape")})
check("legacy single-task body still works", r.status_code == 201 and r.get_json()["task_id"] == r.get_json()["task_ids"][0])

# ---------------------------------------------------------------------------
print("== 3. Dashboard Rebalance Week: button -> existing rebalance route -> refreshed schedule")
c = client()
html = c.get("/dashboard").get_data(as_text=True)
check("dashboard renders the button and the schedule container",
      'id="rebalanceBtn"' in html and 'id="schedule"' in html and 'class="section-head"' in html)
import os
js = open(os.path.join(os.path.dirname(__file__), "..", "static", "dashboard.js")).read()
check("button JS calls the existing rebalance + apply routes",
      '"/api/intelligence/rebalance"' in js and '"/api/intelligence/rebalance/apply"' in js
      and "coming soon" not in js)
due = (datetime.now(timezone.utc) + timedelta(days=4)).date().isoformat()
add_task(c.user_id, "Essay draft", due=due, minutes=120, priority=1)
plan = c.post("/api/intelligence/rebalance", json={"horizon_days": 7})
body = plan.get_json()
check("preview (the call the button makes) succeeds", plan.status_code == 200 and body.get("proposal_id")
      and body.get("best"), jdump(body))
applied = c.post("/api/intelligence/rebalance/apply", json={"proposal_id": body["proposal_id"], "option": body["best"]})
res = applied.get_json()
check("apply of the recommended option saves study blocks", applied.status_code == 200 and res["success"]
      and res["created"] >= 1 and "summary" in res, jdump(res))
blocks = q("SELECT title FROM events WHERE user_id = %s AND is_deleted = 0 AND source <> 'calendar'", c.user_id)
check("blocks are in PostgreSQL", any("Essay draft" in b["title"] for b in blocks), blocks)
fresh = c.get("/dashboard")
check("re-fetched dashboard (what the button swaps in) renders 200 with the schedule",
      fresh.status_code == 200 and 'id="schedule"' in fresh.get_data(as_text=True))
again = c.post("/api/intelligence/rebalance/apply", json={"proposal_id": body["proposal_id"], "option": body["best"]})
check("a double-click can't apply twice (PROPOSAL_CONSUMED)", again.status_code == 409
      and again.get_json()["code"] == "PROPOSAL_CONSUMED")
empty = client().post("/api/intelligence/rebalance", json={"horizon_days": 7}).get_json()
check("no open tasks -> friendly empty message the button shows", empty.get("empty") is True and empty.get("message"))

summary()

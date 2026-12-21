"""Symbolic rules over HTTP + PostgreSQL: the versioned migration, CRUD and ownership, validation
before saving, natural-language compilation (Structured Outputs + repair round), the 14-day
dry-run, and rebalance honouring active rules.

    cd <repo> && DATABASE_URL=postgresql://sp:sp@localhost/spdb timeout 60 python tests/intel_rules.py
Use a THROWAWAY database."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from intel_common import check, summary, client, one, q, jdump, ai_configured
import db
import rules_api

db.ensure_sql_migrations()

NO_MORNING_MATH = """(defrule no-morning-math :hard "No math before noon." (task slot)
  (not (and (string-equal (task-course task) "Math") (< (slot-hour slot) 12.0))))"""


def add_task(uid, title, subject, minutes, priority=2):
    return one("""INSERT INTO planner_tasks (user_id, title, subject, estimated_minutes, priority)
                  VALUES (%s, %s, %s, %s, %s) RETURNING id""", uid, title, subject, minutes, priority)["id"]


def hour(iso):
    t = datetime.fromisoformat(iso)
    return t.hour + t.minute / 60


print("== migration")
check("0001_symbolic_rules recorded in schema_migrations",
      one("SELECT version FROM schema_migrations WHERE version = '0001_symbolic_rules'") is not None)
cols = [r["column_name"] for r in q("SELECT column_name FROM information_schema.columns "
                                    "WHERE table_name = 'symbolic_rules' ORDER BY ordinal_position")]
check("symbolic_rules has the specified columns",
      {"id", "user_id", "name", "kind", "source_nl", "lisp_code", "is_active", "priority", "updated_at"} <= set(cols), cols)
db._sql_migrations_ready = False
db.ensure_sql_migrations()
check("re-running migrations is a no-op", one("SELECT COUNT(*) AS n FROM schema_migrations "
                                              "WHERE version = '0001_symbolic_rules'")["n"] == 1)

print("== CRUD, validation and ownership")
c = client()
r = c.post("/api/rules", json={"lisp_code": NO_MORNING_MATH, "source_nl": "no math before noon", "priority": 5})
rule = r.get_json().get("rule", {})
check("create -> 201 with name/kind taken from the defrule", r.status_code == 201 and rule["name"] == "no-morning-math"
      and rule["kind"] == "hard" and rule["version"] == 1 and rule["priority"] == 5, jdump(r.get_json()))
check("response shows the compiled, pretty-printed S-expression",
      rule["compiled"]["canonical"].startswith("(defrule no-morning-math :hard") and rule["compiled"]["params"] == ["task", "slot"])
rid = rule["id"]
r = c.post("/api/rules", json={"lisp_code": NO_MORNING_MATH})
check("same name again -> 409 RULE_EXISTS", r.status_code == 409 and r.get_json()["code"] == "RULE_EXISTS")
for code, lisp_error in [("(defrule x :hard (task slot) (slot-hour task))", "TYPE_ERROR"),
                         ("(defrule x :hard (task) (eval '(open \"/etc/passwd\")))", "FORBIDDEN_SYMBOL"),
                         ("(defrule x :hard (task) (undefined-thing task))", "COMPILE_ERROR"),
                         ("(defun f (n) (f n)) (defrule x :hard (task) (f 1))", "DEPTH_LIMIT"),
                         ("(defrule x :hard (task)", "SYNTAX_ERROR")]:
    r = c.post("/api/rules", json={"lisp_code": code})
    check(f"invalid rule rejected before saving ({lisp_error})", r.status_code == 400
          and r.get_json()["code"] == "RULE_INVALID" and r.get_json()["lisp_error"] == lisp_error, jdump(r.get_json()))
check("...and nothing invalid was stored", one("SELECT COUNT(*) AS n FROM symbolic_rules WHERE user_id = %s", c.user_id)["n"] == 1)
check("bad priority rejected", c.post("/api/rules", json={"lisp_code": NO_MORNING_MATH.replace("no-morning", "x-morning"),
                                                           "priority": 500}).status_code == 400)

r = c.post(f"/api/rules/{rid}", json={"is_active": False})
check("toggle off keeps the version", r.status_code == 200 and r.get_json()["rule"]["is_active"] is False
      and r.get_json()["rule"]["version"] == 1)
new_code = NO_MORNING_MATH.replace("12.0", "11.0").replace("no-morning-math", "no-early-math")
r = c.post(f"/api/rules/{rid}", json={"lisp_code": new_code, "is_active": True})
check("changing the code bumps the version and renames", r.get_json()["rule"]["version"] == 2
      and r.get_json()["rule"]["name"] == "no-early-math", jdump(r.get_json()))
check("invalid update rejected", c.post(f"/api/rules/{rid}", json={"lisp_code": "(defrule"}).status_code == 400)
c.post(f"/api/rules/{rid}", json={"lisp_code": NO_MORNING_MATH})
listed = c.get("/api/rules").get_json()["rules"]
check("list returns the rule", [x["id"] for x in listed] == [rid] and listed[0]["version"] == 3)

other = client()
check("other users can't see, change, preview or delete it",
      other.get(f"/api/rules/{rid}").status_code == 404
      and other.post(f"/api/rules/{rid}", json={"is_active": False}).status_code == 404
      and other.post("/api/rules/dry-run", json={"rule_id": rid}).status_code == 404
      and other.post(f"/api/rules/{rid}/delete").status_code == 404
      and other.get("/api/rules").get_json()["rules"] == [])

lim = client()
for i in range(rules_api.MAX_RULES_PER_USER):
    lim.post("/api/rules", json={"lisp_code": f"(defrule r{i} :soft (task) 0)"})
r = lim.post("/api/rules", json={"lisp_code": "(defrule one-too-many :soft (task) 0)"})
check(f"at most {rules_api.MAX_RULES_PER_USER} rules per student", r.status_code == 400 and r.get_json()["code"] == "RULE_LIMIT")

print("== rebalance honours active rules")
add_task(c.user_id, "Calc problem sets", "Math", 600, priority=1)
add_task(c.user_id, "Reading", "History", 60)
plan = c.post("/api/intelligence/rebalance", json={"horizon_days": 7}).get_json()
math_blocks = [b for o in plan["options"] for b in o["blocks"] if b["title"] == "Calc problem sets"]
check("every option keeps math out of the morning", math_blocks and all(hour(b["start"]) >= 12 for b in math_blocks),
      [b["start"] for b in math_blocks][:5])
check("plan carries the glass-box trace", plan["symbolic"]["trace"]
      and plan["symbolic"]["trace"][0]["message"].startswith("Blocked by rule `no-morning-math`"), jdump(plan.get("symbolic")))
c.post(f"/api/rules/{rid}", json={"is_active": False})
plan_off = c.post("/api/intelligence/rebalance", json={"horizon_days": 7}).get_json()
check("toggled off -> no rules applied", "symbolic" not in plan_off
      and any(hour(b["start"]) < 12 for b in plan_off["options"][0]["blocks"] if b["title"] == "Calc problem sets"))

print("== dry-run: preview the next 14 days")
r = c.post("/api/rules/dry-run", json={"rule_id": rid})
body = r.get_json()
with_math = [b for b in body["with_rule"]["blocks"] if b["title"] == "Calc problem sets"]
base_math = [b for b in body["baseline"]["blocks"] if b["title"] == "Calc problem sets"]
check("dry-run of a stored (inactive) rule compares before/after", r.status_code == 200 and body["horizon_days"] == 14
      and any(hour(b["start"]) < 12 for b in base_math) and all(hour(b["start"]) >= 12 for b in with_math), jdump(body)[:300])
check("changes list moved blocks with the reason", body["changes"]["moved"]
      and any("no-morning-math" in w for m_ in body["changes"]["moved"] for w in m_["why"]), jdump(body["changes"])[:300])
check("dry-run shows the compiled rule", body["rule"]["canonical"].startswith("(defrule no-morning-math"))
check("dry-run didn't change the stored rule", one("SELECT is_active FROM symbolic_rules WHERE id = %s", rid)["is_active"] is False)
r = c.post("/api/rules/dry-run", json={"lisp_code": "(defrule history-late :soft (task slot) "
                                                    "(if (and (string-equal (task-course task) \"History\") (>= (slot-hour slot) 16)) 50 0))"})
body = r.get_json()
hist = [b for b in body["with_rule"]["blocks"] if b["title"] == "Reading"]
check("dry-run of unsaved code works and shows soft notes", r.status_code == 200 and hist and hour(hist[0]["start"]) >= 16
      and hist[0]["rules"][0]["message"].startswith("Rule `history-late` +50"), jdump(body)[:300])
check("dry-run of invalid code -> 400", c.post("/api/rules/dry-run", json={"lisp_code": "(defrule"}).status_code == 400)
check("dry-run needs a rule", c.post("/api/rules/dry-run", json={}).status_code == 400)
check("dry-run metrics recorded", one("SELECT COUNT(*) AS n FROM ai_request_metrics WHERE user_id = %s AND endpoint = 'rules_dry_run'",
                                      c.user_id)["n"] == 2)

print("== natural language -> Lisp (Structured Outputs)")
c2 = client()
r = c2.post("/api/rules/compile", json={"text": "No math after 7pm"})
check("not configured -> 503", r.status_code == 503 and r.get_json()["code"] == "AI_NOT_CONFIGURED")


class SeqClient:
    """Fake OpenAI client returning a different parsed reply per call."""
    def __init__(self, replies):
        self.replies, self.calls = list(replies), []
        self.chat = SimpleNamespace(completions=SimpleNamespace(parse=self.parse))

    def parse(self, **kwargs):
        self.calls.append(kwargs)
        parsed = self.replies.pop(0)
        msg = SimpleNamespace(parsed=parsed, refusal=None)
        return SimpleNamespace(choices=[SimpleNamespace(message=msg)], model="gpt-test",
                               usage=SimpleNamespace(prompt_tokens=100, completion_tokens=50, total_tokens=150))


D = rules_api.RuleDraft
late_math = D(name="no-late-math", kind="hard", summary="No math problem sets after 7 PM.",
              lisp_code='(defrule no-late-math :hard (task slot) (not (and (string-equal (task-course task) "Math") (>= (slot-hour slot) 19.0))))')
bad_exam = D(name="exam-recovery", kind="hard", summary="30 minutes after exams.",
             lisp_code="(defrule exam-recovery :hard (slot state) (every #'exam-ok (day-events state slot)))")
good_exam = D(name="exam-recovery", kind="hard", summary="30 minutes after exams.",
              lisp_code="""(defrule exam-recovery :hard (slot state)
  (every (lambda (e) (or (not (search "exam" (string-downcase (event-title e))))
                         (< (minutes-since-event-end e slot) 0) (>= (minutes-since-event-end e slot) 30)))
         (day-events state slot)))""")
tue = D(name="tuesday-p1-first", kind="soft", summary="Front-load P1 tasks on Tuesdays.",
        lisp_code="(defrule tuesday-p1-first :soft (task slot) (if (and (eq (task-priority task) :p1) (eq (slot-day-of-week slot) :tue)) (max 0 (- 40 (* 4 (- (slot-hour slot) 8)))) 0))")
fake = SeqClient([rules_api.RuleCompileReply(rules=[late_math, bad_exam, tue], unsupported=[]),
                  rules_api.RuleCompileReply(rules=[late_math, good_exam, tue], unsupported=["mood tracking"])])
text = "Never put math problem sets after 7 PM, always give me a 30-minute break after exams, and front-load P1 tasks on Tuesdays"
with ai_configured(fake):
    r = c2.post("/api/rules/compile", json={"text": text, "save": True})
body = r.get_json()
check("compile -> 3 validated rules", r.status_code == 200 and [x["valid"] for x in body["rules"]] == [True, True, True]
      and [x["name"] for x in body["rules"]] == ["no-late-math", "exam-recovery", "tuesday-p1-first"], jdump(body)[:400])
check("uses Structured Outputs with the strict RuleCompileReply schema", fake.calls[0]["response_format"] is rules_api.RuleCompileReply)
first = fake.calls[0]["messages"]
check("one system prompt, then the student's words", [m_["role"] for m_ in first] == ["system", "user"] and first[1]["content"] == text)
check("invalid draft triggered one repair round with the engine's error",
      len(fake.calls) == 2 and "undefined function exam-ok" in fake.calls[1]["messages"][-1]["content"])
check("unsupported parts are reported", body["unsupported"] == ["mood tracking"])
stored = q("SELECT name, kind, source_nl, is_active FROM symbolic_rules WHERE user_id = %s ORDER BY id", c2.user_id)
check("save=true stored all three, with the original text", body["saved"] == 3
      and [s["name"] for s in stored] == ["no-late-math", "exam-recovery", "tuesday-p1-first"]
      and all(s["source_nl"] == text and s["is_active"] for s in stored), stored)
check("compile metric logged", one("SELECT status, total_tokens FROM ai_request_metrics WHERE user_id = %s "
                                   "AND endpoint = 'rules_compile'", c2.user_id) == {"status": "ok", "total_tokens": 300})

still_bad = SeqClient([rules_api.RuleCompileReply(rules=[bad_exam], unsupported=[]),
                       rules_api.RuleCompileReply(rules=[bad_exam], unsupported=[])])
with ai_configured(still_bad):
    body = c2.post("/api/rules/compile", json={"text": "break after exams", "save": True}).get_json()
check("a draft that stays invalid is returned with its error and never saved",
      body["rules"][0]["valid"] is False and "exam-ok" in body["rules"][0]["error"] and body["saved"] == 0)
check("empty / too long text rejected", c2.post("/api/rules/compile", json={"text": " "}).status_code == 400
      and c2.post("/api/rules/compile", json={"text": "x" * 600}).status_code == 400)

summary()

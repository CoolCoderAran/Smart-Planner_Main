"""Symbolic rules over HTTP + PostgreSQL: CRUD, versioning and ownership, validation before
saving (every Lisp error class), the per-student limit, rebalance honouring active rules with a
glass-box trace, the 14-day dry-run (stored and unsaved code), and natural language -> Lisp via
Structured Outputs with one repair round."""
from datetime import datetime

import pytest

import rules_api
from support.clock import days_ahead, noon_zone
from support.fakes import FakeOpenAI, completion
from support.samples import RULES

NO_MORNING_MATH = RULES["no_morning_math"]


def hour(iso):
    t = datetime.fromisoformat(iso)
    return t.hour + t.minute / 60


def create(c, code=NO_MORNING_MATH, **kw):
    return c.post("/api/rules", json={"lisp_code": code, **kw})


@pytest.fixture
def student(client, seed):
    """A student with the no-morning-math rule and two tasks to schedule."""
    rule = create(client, source_nl="no math before noon", priority=5).get_json()["rule"]
    seed.task(client.user_id, "Calc problem sets", subject="Math", estimated_minutes=600, priority=1)
    seed.task(client.user_id, "Reading", subject="History", estimated_minutes=60, priority=2)
    client.rule_id = rule["id"]
    return client


def test_create_takes_name_and_kind_from_the_defrule_and_returns_the_compiled_form(client):
    r = create(client, source_nl="no math before noon", priority=5)
    rule = r.get_json()["rule"]
    assert r.status_code == 201 and rule["name"] == "no-morning-math" and rule["kind"] == "hard"
    assert rule["version"] == 1 and rule["priority"] == 5
    assert rule["compiled"]["canonical"].startswith("(defrule no-morning-math :hard")
    assert rule["compiled"]["params"] == ["task", "slot"]
    again = create(client)
    assert again.status_code == 409 and again.get_json()["code"] == "RULE_EXISTS"


@pytest.mark.parametrize("code, lisp_error", [
    ("(defrule x :hard (task slot) (slot-hour task))", "TYPE_ERROR"),
    ("(defrule x :hard (task) (eval '(open \"/etc/passwd\")))", "FORBIDDEN_SYMBOL"),
    ("(defrule x :hard (task) (undefined-thing task))", "COMPILE_ERROR"),
    ("(defun f (n) (f n)) (defrule x :hard (task) (f 1))", "DEPTH_LIMIT"),
    ("(defrule x :hard (task)", "SYNTAX_ERROR"),
    ("(defun) (defrule x :hard (task) t)", "COMPILE_ERROR"),            # used to escape as a Python IndexError
])
def test_invalid_rules_are_rejected_before_saving(client, sql, code, lisp_error):
    r = create(client, code)
    assert r.status_code == 400 and r.get_json()["code"] == "RULE_INVALID" and r.get_json()["lisp_error"] == lisp_error
    assert sql.scalar("SELECT COUNT(*) FROM symbolic_rules WHERE user_id = %s", client.user_id) == 0


@pytest.mark.parametrize("body", [{"lisp_code": NO_MORNING_MATH.replace("no-morning", "x-morning"), "priority": 500},
                                  {"lisp_code": ""}, {"lisp_code": "x" * 5000}, {}, {"lisp_code": 42}])
def test_bad_fields_are_rejected(client, body):
    assert client.post("/api/rules", json=body).status_code == 400


def test_toggle_update_version_bump_and_list(student):
    rid = student.rule_id
    r = student.post(f"/api/rules/{rid}", json={"is_active": False})
    assert r.status_code == 200 and r.get_json()["rule"]["is_active"] is False and r.get_json()["rule"]["version"] == 1
    new_code = NO_MORNING_MATH.replace("12.0", "11.0").replace("no-morning-math", "no-early-math")
    r = student.post(f"/api/rules/{rid}", json={"lisp_code": new_code, "is_active": True})
    assert r.get_json()["rule"]["version"] == 2 and r.get_json()["rule"]["name"] == "no-early-math"
    assert student.post(f"/api/rules/{rid}", json={"lisp_code": "(defrule"}).status_code == 400
    student.post(f"/api/rules/{rid}", json={"lisp_code": NO_MORNING_MATH})
    listed = student.get("/api/rules").get_json()["rules"]
    assert [x["id"] for x in listed] == [rid] and listed[0]["version"] == 3


def test_two_rules_cannot_get_the_same_name(student):
    other = create(student, RULES["no_late_math"]).get_json()["rule"]
    r = student.post(f"/api/rules/{other['id']}", json={"lisp_code": NO_MORNING_MATH, "priority": 9})
    assert r.status_code == 409 and r.get_json()["code"] == "RULE_EXISTS"
    listed = {x["id"]: x for x in student.get("/api/rules").get_json()["rules"]}
    assert (listed[other["id"]]["name"], listed[other["id"]]["version"], listed[other["id"]]["priority"]) == ("no-late-math", 1, other["priority"])
    assert student.post(f"/api/rules/{other['id']}", json={"is_active": False}).status_code == 200                # still usable


def test_rules_are_private(student, make_client):
    other, rid = make_client(), student.rule_id
    assert other.get(f"/api/rules/{rid}").status_code == 404
    assert other.post(f"/api/rules/{rid}", json={"is_active": False}).status_code == 404
    assert other.post("/api/rules/dry-run", json={"rule_id": rid}).status_code == 404
    assert other.post(f"/api/rules/{rid}/delete").status_code == 404
    assert other.delete(f"/api/rules/{rid}").status_code == 404
    assert other.get("/api/rules").get_json()["rules"] == []


def test_delete_removes_the_rule(student, sql):
    assert student.post(f"/api/rules/{student.rule_id}/delete").status_code == 200
    assert sql.scalar("SELECT COUNT(*) FROM symbolic_rules WHERE id = %s", student.rule_id) == 0
    assert student.get(f"/api/rules/{student.rule_id}").status_code == 404


def test_at_most_the_rule_limit_per_student(client):
    for i in range(rules_api.MAX_RULES_PER_USER):
        assert create(client, f"(defrule r{i} :soft (task) 0)").status_code == 201
    r = create(client, "(defrule one-too-many :soft (task) 0)")
    assert r.status_code == 400 and r.get_json()["code"] == "RULE_LIMIT"


def test_rebalance_honours_active_rules_and_carries_the_trace(student):
    plan = student.post("/api/intelligence/rebalance", json={"horizon_days": 7}).get_json()
    math_blocks = [b for o in plan["options"] for b in o["blocks"] if b["title"] == "Calc problem sets"]
    assert math_blocks and all(hour(b["start"]) >= 12 for b in math_blocks)
    assert plan["symbolic"]["trace"][0]["message"].startswith("Blocked by rule `no-morning-math`")
    student.post(f"/api/rules/{student.rule_id}", json={"is_active": False})
    plan_off = student.post("/api/intelligence/rebalance", json={"horizon_days": 7}).get_json()
    assert "symbolic" not in plan_off
    assert any(hour(b["start"]) < 12 for b in plan_off["options"][0]["blocks"] if b["title"] == "Calc problem sets")


def test_dry_run_of_a_stored_inactive_rule_compares_before_and_after(student, sql):
    student.post(f"/api/rules/{student.rule_id}", json={"is_active": False})
    r = student.post("/api/rules/dry-run", json={"rule_id": student.rule_id})
    body = r.get_json()
    with_math = [b for b in body["with_rule"]["blocks"] if b["title"] == "Calc problem sets"]
    base_math = [b for b in body["baseline"]["blocks"] if b["title"] == "Calc problem sets"]
    assert r.status_code == 200 and body["horizon_days"] == 14
    assert any(hour(b["start"]) < 12 for b in base_math) and all(hour(b["start"]) >= 12 for b in with_math)
    assert body["changes"]["moved"] and any("no-morning-math" in w for m in body["changes"]["moved"] for w in m["why"])
    assert body["rule"]["canonical"].startswith("(defrule no-morning-math")
    assert sql.scalar("SELECT is_active FROM symbolic_rules WHERE id = %s", student.rule_id) is False   # unchanged


def test_dry_run_shows_what_drops_out_of_a_full_week_and_what_takes_its_place(make_client, seed):
    """One free hour in two weeks: without the rule it goes to Math, with it to History."""
    c = make_client(noon_zone())
    c.post("/api/intelligence/preferences", json={"work_start": "09:00", "work_end": "10:00", "block_minutes": 60})
    seed.event(c.user_id, "Field trip", days_ahead(2)[:10], days_ahead(20)[:10], is_all_day=1, source="calendar")      # today's hour is over
    math = seed.task(c.user_id, "Problem set", subject="Math", estimated_minutes=60, priority=1)
    history = seed.task(c.user_id, "Reading", subject="History", estimated_minutes=60, priority=3)
    changes = c.post("/api/rules/dry-run", json={"lisp_code": RULES["never_math"]}).get_json()["changes"]
    assert changes["moved"] == [] and [x["task_id"] for x in changes["added"]] == [history]
    (gone,) = changes["removed"]
    assert gone["task_id"] == math and gone["from"] == changes["added"][0]["to"]
    assert gone["why"][0].startswith("Blocked by rule `never-math`: ")


def test_dry_run_of_unsaved_code_shows_soft_notes_and_records_metrics(student, sql):
    r = student.post("/api/rules/dry-run", json={"lisp_code": "(defrule history-late :soft (task slot) "
                                                              "(if (and (string-equal (task-course task) \"History\") "
                                                              "(>= (slot-hour slot) 16)) 50 0))"})
    hist = [b for b in r.get_json()["with_rule"]["blocks"] if b["title"] == "Reading"]
    assert r.status_code == 200 and hist and hour(hist[0]["start"]) >= 16
    assert hist[0]["rules"][0]["message"].startswith("Rule `history-late` +50")
    assert student.post("/api/rules/dry-run", json={"lisp_code": "(defrule"}).status_code == 400
    assert student.post("/api/rules/dry-run", json={}).status_code == 400
    assert sql.scalar("SELECT COUNT(*) FROM ai_request_metrics WHERE user_id = %s AND endpoint = 'rules_dry_run'",
                      student.user_id) == 1


# --------------------------------------------------------------------------- natural language -> Lisp
D = rules_api.RuleDraft
LATE_MATH = D(name="no-late-math", kind="hard", summary="No math problem sets after 7 PM.",
              lisp_code='(defrule no-late-math :hard (task slot) (not (and (string-equal (task-course task) "Math") '
                        '(>= (slot-hour slot) 19.0))))')
BAD_EXAM = D(name="exam-recovery", kind="hard", summary="30 minutes after exams.",
             lisp_code="(defrule exam-recovery :hard (slot state) (every #'exam-ok (day-events state slot)))")
GOOD_EXAM = D(name="exam-recovery", kind="hard", summary="30 minutes after exams.", lisp_code=RULES["exam_recovery"])
TUESDAY = D(name="tuesday-p1-first", kind="soft", summary="Front-load P1 tasks on Tuesdays.",
            lisp_code="(defrule tuesday-p1-first :soft (task slot) (if (and (eq (task-priority task) :p1) "
                      "(eq (slot-day-of-week slot) :tue)) (max 0 (- 40 (* 4 (- (slot-hour slot) 8)))) 0))")
TEXT = ("Never put math problem sets after 7 PM, always give me a 30-minute break after exams, "
        "and front-load P1 tasks on Tuesdays")


def reply(*drafts, unsupported=()):
    return completion(parsed=rules_api.RuleCompileReply(rules=list(drafts), unsupported=list(unsupported)),
                      usage=(100, 50))


def test_compile_without_a_key_is_503(client):
    r = client.post("/api/rules/compile", json={"text": "No math after 7pm"})
    assert r.status_code == 503 and r.get_json()["code"] == "AI_NOT_CONFIGURED"


def test_compile_validates_repairs_once_and_saves(client, use_ai, sql):
    fake = use_ai(fake=FakeOpenAI(reply(LATE_MATH, BAD_EXAM, TUESDAY),
                                  reply(LATE_MATH, GOOD_EXAM, TUESDAY, unsupported=["mood tracking"])))
    body = client.post("/api/rules/compile", json={"text": TEXT, "save": True}).get_json()
    assert [x["valid"] for x in body["rules"]] == [True, True, True]
    assert [x["name"] for x in body["rules"]] == ["no-late-math", "exam-recovery", "tuesday-p1-first"]
    assert fake.calls[0]["response_format"] is rules_api.RuleCompileReply
    assert [m["role"] for m in fake.calls[0]["messages"]] == ["system", "user"]
    assert fake.calls[0]["messages"][1]["content"] == TEXT
    assert len(fake.calls) == 2 and "undefined function exam-ok" in fake.calls[1]["messages"][-1]["content"]
    assert body["unsupported"] == ["mood tracking"]
    stored = sql("SELECT name, kind, source_nl, is_active FROM symbolic_rules WHERE user_id = %s ORDER BY id", client.user_id)
    assert body["saved"] == 3 and [s["name"] for s in stored] == ["no-late-math", "exam-recovery", "tuesday-p1-first"]
    assert all(s["source_nl"] == TEXT and s["is_active"] for s in stored)
    assert sql.one("SELECT status, total_tokens FROM ai_request_metrics WHERE user_id = %s AND endpoint = 'rules_compile'",
                   client.user_id) == {"status": "ok", "total_tokens": 300}


def test_a_draft_that_stays_invalid_is_returned_with_its_error_and_never_saved(client, use_ai):
    use_ai(reply(BAD_EXAM), reply(BAD_EXAM))
    body = client.post("/api/rules/compile", json={"text": "break after exams", "save": True}).get_json()
    assert body["rules"][0]["valid"] is False and "exam-ok" in body["rules"][0]["error"] and body["saved"] == 0


@pytest.mark.parametrize("text", [" ", "", "x" * 600])
def test_compile_rejects_empty_and_too_long_text(client, use_ai, text):
    use_ai(reply(LATE_MATH))
    assert client.post("/api/rules/compile", json={"text": text}).status_code == 400


# --------------------------------------------------------------------------- rules that stop working after they were saved
def test_a_stored_rule_the_engine_no_longer_accepts_is_skipped_and_reported_never_a_crash(student, sql):
    """For example saved before the sandbox forbade something."""
    sql("""UPDATE symbolic_rules SET lisp_code = '(defrule no-morning-math :hard (task) (eval task))', version = version + 1
            WHERE id = %s""", student.rule_id)
    plan = student.post("/api/intelligence/rebalance", json={"time_budget_ms": 250}).get_json()
    assert plan["options"][0]["blocks"] and any("no-morning-math" in w and "skipped" in w for w in plan["warnings"])
    r = student.post("/api/rules/dry-run", json={"rule_id": student.rule_id})
    assert r.status_code == 400 and r.get_json()["code"] == "RULE_INVALID" and r.get_json()["lisp_error"] == "FORBIDDEN_SYMBOL"
    detail = student.get(f"/api/rules/{student.rule_id}").get_json()["rule"]
    assert detail["compiled"] is None and "not allowed" in detail["compile_error"]


@pytest.mark.parametrize("body, code", [({"rule_id": "first"}, "VALIDATION_ERROR"), ({"rule_id": 2_000_000_000}, "RULE_NOT_FOUND"),
                                        ({"lisp_code": NO_MORNING_MATH, "priority": "high"}, "VALIDATION_ERROR"),
                                        ({"lisp_code": NO_MORNING_MATH, "priority": 101}, "VALIDATION_ERROR")])
def test_a_preview_of_nothing_usable_says_why(student, body, code):
    r = student.post("/api/rules/dry-run", json=body)
    assert r.status_code in (400, 404) and r.get_json()["code"] == code


def test_a_preview_without_open_tasks_is_empty_not_an_error(client):
    body = client.post("/api/rules/dry-run", json={"lisp_code": NO_MORNING_MATH}).get_json()
    assert body["success"] and body["empty"] and body["rule"]["name"] == "no-morning-math"

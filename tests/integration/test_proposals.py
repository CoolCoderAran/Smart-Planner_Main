"""One-shot proposals (rebalance, Rescue My Week, syllabus import): a preview is written at most
once however many tabs press Apply at the same moment, expires, costs quota, and never survives a
crash inside the optimizer. (What each plan contains is tested in test_rebalance_api.py,
test_cognitive_api.py and test_syllabus_api.py.)"""
from datetime import datetime, timedelta, timezone

import pytest

import cognitive_api
import crisis_recovery
import focus_drift
import intelligence
import mcts_scheduler
import revisions
import rules_api
import syllabus_ingest
from support.fakes import completion
from support.samples import SYLLABUS_EXTRACTION


def soon(days):
    return (datetime.now(timezone.utc) + timedelta(days=days)).date().isoformat()


KINDS = {      # kind -> (preview url, preview body, apply url, extra apply fields, table)
    "rebalance": ("/api/intelligence/rebalance", {"time_budget_ms": 250}, "/api/intelligence/rebalance/apply", {}, "ai_proposals"),
    "rescue": ("/api/rescue/propose", {}, "/api/rescue/apply", {"plan": "protected"}, "rescue_proposals"),
    "syllabus": ("/api/intelligence/ingest", {"text": "Problem set 1 due Friday. Midterm in Week 3.",
                                              "semester_start_date": "2026-01-12"}, "/api/intelligence/ingest/apply", {}, "ai_proposals"),
}


@pytest.fixture
def student(client, seed, use_ai):
    use_ai(completion(parsed=syllabus_ingest.SyllabusExtraction.model_validate(SYLLABUS_EXTRACTION)))
    for i in range(3):
        seed.task(client.user_id, f"Essay {i}", due_date=soon(4), estimated_minutes=90)
    return client


@pytest.fixture
def written(sql):
    """What applying any proposal can create."""
    return lambda uid: tuple(sql.scalar(f"SELECT COUNT(*) FROM {t} WHERE user_id = %s", uid)
                             for t in ("planner_tasks", "events", "ai_revisions"))


def preview(c, kind):
    url, body, apply_url, extra, _table = KINDS[kind]
    return apply_url, {"proposal_id": c.post(url, json=body).get_json()["proposal_id"], **extra}


@pytest.mark.parametrize("kind", KINDS)
def test_two_tabs_applying_one_proposal_at_the_same_moment_write_it_once(student, written, meet, at_once, kind):
    url, body = preview(student, kind)
    before = written(student.user_id)
    # Hold both requests until each has read the proposal as "not applied yet".
    meet(*((revisions, "load_json") if kind == "rescue" else (intelligence, "_load_proposal")))
    answers = at_once(*[lambda: student.other_device().post(url, json=body) for _ in range(2)])
    assert sorted(r.status_code // 100 for r in answers) == [2, 4]
    loser = next(r for r in answers if r.status_code >= 400)
    assert loser.status_code == 409 and loser.get_json()["code"] == "PROPOSAL_CONSUMED"
    after = written(student.user_id)
    assert after[2] - before[2] == 1 and after > before                                 # one revision, one set of rows


@pytest.mark.parametrize("kind", KINDS)
def test_an_old_proposal_expires_and_writes_nothing(student, sql, written, kind):
    url, body = preview(student, kind)
    before = written(student.user_id)
    sql(f"UPDATE {KINDS[kind][4]} SET created_at = now() - interval '2 days' WHERE id = %s", body["proposal_id"])
    r = student.post(url, json=body)
    assert r.status_code == 410 and r.get_json()["code"] == "PROPOSAL_EXPIRED" and written(student.user_id) == before


@pytest.mark.parametrize("kind", KINDS)
def test_a_proposal_id_must_be_a_real_one_of_the_right_kind(student, kind):
    url, body = preview(student, kind)
    for bad in (None, "first", [], {}):
        r = student.post(url, json={**body, "proposal_id": bad})
        assert r.status_code == 400 and r.get_json()["code"] == "INVALID_PROPOSAL", bad
    other_url, _ = preview(student, "syllabus" if kind == "rebalance" else "rebalance")
    if kind != "rescue":                                      # rebalance and syllabus previews share a table
        assert student.post(other_url, json=body).status_code == 404


def test_only_options_and_items_that_are_in_the_preview_can_be_applied(student, written):
    before = written(student.user_id)
    url, body = preview(student, "rebalance")
    assert student.post(url, json={**body, "option": "secret"}).get_json()["code"] == "INVALID_OPTION"
    url, body = preview(student, "syllabus")
    assert student.post(url, json={**body, "refs": "t1"}).get_json()["code"] == "VALIDATION_ERROR"
    assert written(student.user_id) == before


# --------------------------------------------------------------------------- a crash in the optimizer
@pytest.mark.parametrize("url, body, broken, code", [
    ("/api/intelligence/rebalance", {}, (mcts_scheduler, "optimize"), "SCHEDULER_ERROR"),
    ("/api/rescue/propose", {}, (mcts_scheduler, "optimize"), "SCHEDULER_ERROR"),
    ("/api/rules/dry-run", {"lisp_code": "(defrule ok :hard (task) t)"}, (mcts_scheduler, "optimize"), "SCHEDULER_ERROR"),
    ("/focus/drift/shift", None, (focus_drift, "plan_shift"), "SCHEDULER_ERROR"),
    ("/api/risk/summary", "GET", (crisis_recovery, "forecast"), "RISK_ERROR"),
])
def test_a_crash_in_the_optimizer_is_a_clean_error_that_saves_nothing(student, sql, monkeypatch, url, body, broken, code):
    if body is None:                                          # drift needs a running session and a block to shift
        plan_url, plan = preview(student, "rebalance")
        assert student.post(plan_url, json=plan).status_code == 200
        body = {"session_id": student.post("/focus/start", json={"planned_minutes": 25}).get_json()["session_id"]}

    def crash(*_args, **_kw):
        raise RuntimeError("a bug in the search")
    monkeypatch.setattr(*broken, crash)
    saved = "SELECT (SELECT COUNT(*) FROM ai_proposals WHERE user_id = %s) + (SELECT COUNT(*) FROM rescue_proposals WHERE user_id = %s)"
    before = sql.scalar(saved, student.user_id, student.user_id)
    r = student.get(url) if body == "GET" else student.post(url, json=body)
    assert r.status_code == 500 and r.get_json()["code"] == code and "a bug in the search" not in r.get_data(as_text=True)
    assert sql.scalar(saved, student.user_id, student.user_id) == before


# --------------------------------------------------------------------------- quotas for the CPU-heavy endpoints
@pytest.mark.parametrize("url, body, row, per_minute, per_day", [
    ("/api/intelligence/rebalance", {}, "INSERT INTO ai_proposals (user_id, kind, payload, created_at) SELECT %s, 'rebalance', '{}',",
     intelligence.REBALANCE_PER_MINUTE, intelligence.REBALANCE_PER_DAY),
    ("/api/rescue/propose", {}, "INSERT INTO rescue_proposals (user_id, payload, created_at) SELECT %s, '{}',",
     cognitive_api.RESCUE_PER_MINUTE, cognitive_api.RESCUE_PER_DAY),
    ("/api/rules/dry-run", {"lisp_code": "(defrule ok :hard (task) t)"},
     "INSERT INTO ai_request_metrics (user_id, endpoint, status, created_at) SELECT %s, 'rules_dry_run', 'ok',",
     rules_api.DRY_RUN_PER_MINUTE, rules_api.DRY_RUN_PER_DAY),
], ids=["rebalance", "rescue", "rule preview"])
def test_cpu_heavy_previews_are_limited_per_minute_and_per_day(student, sql, url, body, row, per_minute, per_day):
    def earlier(age, n):
        sql(f"{row} now() - interval '{age}' FROM generate_series(1, %s)", student.user_id, n)
    earlier("2 minutes", per_minute)                                                    # an older burst doesn't count
    assert student.post(url, json=body).status_code == 200
    earlier("10 seconds", per_minute)
    r = student.post(url, json=body)
    assert r.status_code == 429 and r.get_json()["code"] == "RATE_LIMITED" and "wait a moment" in r.get_json()["error"]
    earlier("2 hours", per_day)
    r = student.post(url, json=body)
    assert r.status_code == 429 and "Try again tomorrow" in r.get_json()["error"]

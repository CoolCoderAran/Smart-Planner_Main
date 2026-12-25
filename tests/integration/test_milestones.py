"""The funnel milestones: each one once, only for what a student really did, and nothing in it that says more about them."""
import os
import re
from datetime import datetime, timedelta, timezone

import psycopg
import pytest
from psycopg.rows import dict_row

import ai_metrics
import calendar_engine
import db
import milestones
import planner
import sample_seeder
from support.samples import RULES


@pytest.fixture
def reached(sql):
    """``reached(client)`` -> {milestone: status}"""
    def of(who):
        rows = sql("SELECT endpoint, status FROM ai_request_metrics WHERE user_id = %s AND endpoint LIKE 'milestone:%%' ORDER BY id", getattr(who, "user_id", who))
        assert len({r["endpoint"] for r in rows}) == len(rows)
        return {r["endpoint"].removeprefix(milestones.PREFIX): r["status"] for r in rows}
    return of


def rescue(c):
    plan = c.post("/api/rescue/propose", json={}).get_json()
    return c.post("/api/rescue/apply", json={"proposal_id": plan["proposal_id"], "plan": plan["plans"][0]["key"]})


def test_the_whole_way_from_the_welcome_to_the_first_rescue(make_client, reached, sql):
    c = make_client(onboarding_completed=False)
    steps = []
    for act in (
        lambda: c.post("/api/onboarding/complete", json={"study_mode": "balanced", "skip_sample": True}),
        lambda: c.post("/planner/quick-add", json={"title": "Private: call Dr. Miller", "due_date": (datetime.now(timezone.utc) + timedelta(days=2)).date().isoformat()}),
        lambda: c.post("/api/rules", json={"lisp_code": RULES["no_late_math"]}),
        lambda: c.post("/focus/complete", json={"session_id": c.post("/focus/start", json={"planned_minutes": 25}).get_json()["session_id"]}),
        lambda: rescue(c),
    ):
        for _ in range(2):                                              # the second time is not a first time
            act()
        steps.append(reached(c))
    assert [list(s) for s in steps] == [list(milestones.MILESTONES[:n]) for n in range(1, 6)] and set(steps[-1].values()) == {"ok"}
    for row in sql("SELECT * FROM ai_request_metrics WHERE user_id = %s AND endpoint LIKE 'milestone:%%'", c.user_id):
        kept = {k: v for k, v in row.items() if v is not None}
        assert set(kept) == {"id", "user_id", "endpoint", "status", "latency_ms", "created_at"} and kept["latency_ms"] == 0       # who, what, when


@pytest.mark.parametrize("body, status", [({"skip": True}, "skipped"), ({"skip": True, "study_mode": "balanced"}, "skipped"),
                                          ({"study_mode": "balanced", "sample": "semester"}, "ok")])
def test_leaving_the_welcome_steps_is_told_apart_and_sample_data_counts_for_nothing(make_client, reached, body, status):
    c = make_client(onboarding_completed=False)
    assert c.post("/api/onboarding/complete", json=body).status_code == 200
    assert c.post("/api/onboarding/complete", json={"study_mode": "finals_crunch"}).get_json()["already_completed"] is True
    assert reached(c) == {"onboarding_completed": status}


def test_a_refused_answer_is_no_milestone(make_client, reached):
    c = make_client(onboarding_completed=False)
    c.post("/api/onboarding/complete", json={"study_mode": "nonsense"})
    c.post("/planner/add", json={"title": " "})
    c.post("/planner/quick-add", json={"title": "x", "due_date": "never"})
    c.post("/api/rules", json={"lisp_code": "(defrule broken"})
    c.post("/focus/complete", json={"session_id": 1})
    c.post("/api/rescue/apply", json={"proposal_id": "x", "plan": "sprint"})
    assert reached(c) == {}


@pytest.mark.parametrize("url, body", [("/planner/add", {"title": "Essay"}), ("/planner/quick-add", {"title": "Essay"}),
                                       ("/api/ai/accept_task", {"proposed_tasks": [{"title": "Essay"}]})])
def test_every_way_to_add_a_task_counts(client, reached, url, body):
    assert client.post(url, json=body).status_code == 201
    assert reached(client) == {"first_task": "ok"}


def test_what_the_student_did_not_add_does_not_count(client, app, reached, sql):
    with app.app_context():
        conn = db.get_db()
        calendar_engine._create_google_task(conn, client.user_id, type("Remote", (), {"title": "From Google", "description": "", "is_all_day": True, "start_time": "2030-01-01"}),
                                            timezone.utc)
        sample_seeder.seed_sample_week(client.user_id, "balanced", conn=conn)
        weekly = planner.insert_task(conn, client.user_id, title="Weekly", recurrence="daily")
        conn.commit()
    client.post(f"/planner/toggle/{weekly}")                             # makes the next one
    assert sql.scalar("SELECT count(*) FROM planner_tasks WHERE user_id = %s AND title = 'Weekly'", client.user_id) == 2
    assert reached(client) == {}


def test_the_questions_in_the_readme_have_answers(make_client, sql):
    """Whoever runs Syllabix copies these from the README."""
    with open(os.path.join(os.path.dirname(__file__), "..", "..", "README.md"), encoding="utf-8") as readme:
        wrote, funnel = re.findall(r"```sql\n(.*?);\n```", readme.read(), re.S)
    long_ago = "1999-01-06 12:00:00"                                                # a week of their own
    everything, only_a_task, nothing = make_client(created_at=long_ago), make_client(created_at=long_ago), make_client(created_at=long_ago)
    for name in milestones.MILESTONES:
        sql.insert("ai_request_metrics", user_id=everything.user_id, endpoint=milestones.PREFIX + name, status="ok")
    only_a_task.post("/planner/add", json={"title": "Essay"})
    only_a_task.post("/api/feedback", json={"message": "Hello from the README", "route": "/planner"})
    sql.insert("ai_request_metrics", user_id=nothing.user_id, endpoint="milestone:onboarding_completed", status="skipped")
    week = next(row for row in sql(funnel.replace("%", "%%")) if row["signed_up"].isoformat() == "1999-01-04")
    assert list(week.values())[1:] == [3, 1, 2, 1, 1, 1]
    assert sql(wrote)[0]["message"] == "Hello from the README"


def test_telemetry_never_gets_in_the_way(client, reached, monkeypatch, caplog, sql):
    monkeypatch.setattr(milestones, "PREFIX", None)                      # a broken statement, say
    r = client.post("/planner/add", json={"title": "Secret plan"})
    assert r.status_code == 201 and sql.scalar("SELECT count(*) FROM planner_tasks WHERE user_id = %s", client.user_id) == 1
    assert "Could not note a milestone" in caplog.text and "Secret plan" not in caplog.text


def test_milestones_outlive_the_metrics_around_them_but_not_the_account(client, app, reached, sql, monkeypatch):
    client.post("/planner/add", json={"title": "Essay"})
    monkeypatch.setattr(ai_metrics, "METRICS_KEEP", 3)
    for _ in range(6):
        ai_metrics.log_request(client.user_id, "chat", "ok")
    assert sql.scalar("SELECT count(*) FROM ai_request_metrics WHERE user_id = %s", client.user_id) == 4 and reached(client) == {"first_task": "ok"}
    sql("DELETE FROM users WHERE id = %s", client.user_id)
    assert sql.scalar("SELECT count(*) FROM ai_request_metrics WHERE user_id = %s", client.user_id) == 0


def test_accounts_from_before_get_the_real_dates(scratch_database, monkeypatch):
    """Otherwise the next task of somebody who has used Syllabix for a year would be their "first"."""
    files = db._migration_files()
    cut = next(i for i, (version, _path) in enumerate(files) if version.startswith("0009"))
    with psycopg.connect(scratch_database("milestones"), row_factory=dict_row) as conn:
        db._create_schema(conn)
        monkeypatch.setattr(db, "_migration_files", lambda: files[:cut])
        db.apply_sql_migrations(conn)
        for name, done in ("veteran", True), ("newcomer", False), ("sampler", True):
            conn.execute("INSERT INTO users (username, password_hash, onboarding_completed, created_at) VALUES (%s, 'x', %s, '2026-01-01')", (name, done))
        ids = {r["username"]: r["id"] for r in conn.execute("SELECT id, username FROM users").fetchall()}
        for owner, sample in ("veteran", False), ("sampler", True):
            for day in "2026-02-03 10:00", "2026-02-01 10:00":
                conn.execute("INSERT INTO planner_tasks (user_id, title, created_at, is_sample) VALUES (%s, 'x', %s, %s)", (ids[owner], day, sample))
                conn.execute("INSERT INTO focus_sessions (user_id, status, completed_at, is_sample) VALUES (%s, 'completed', %s, %s)", (ids[owner], day, sample))
        conn.execute("INSERT INTO focus_sessions (user_id, status, completed_at) VALUES (%s, 'abandoned', '2026-01-02')", (ids["veteran"],))
        conn.execute("INSERT INTO symbolic_rules (user_id, name, kind, lisp_code, created_at) VALUES (%s, 'r', 'hard', '(x)', '2026-03-01 10:00+00')", (ids["veteran"],))
        for kind, day in ("rebalance", 4), ("rescue", 6), ("rescue", 5):
            conn.execute("INSERT INTO ai_revisions (user_id, kind, summary, created_at) VALUES (%s, %s, '', %s)", (ids["veteran"], kind, f"2026-04-0{day} 10:00+00"))
        monkeypatch.setattr(db, "_migration_files", lambda: files[:cut + 1])
        assert len(db.apply_sql_migrations(conn)) == 1
        rows = conn.execute("SELECT user_id, endpoint, status, created_at AT TIME ZONE 'UTC' AS at FROM ai_request_metrics").fetchall()
        conn.rollback()
    assert {(r["user_id"], r["endpoint"], f"{r['at']:%m-%d %H}") for r in rows} == {
        (ids["veteran"], "milestone:onboarding_completed", "01-01 00"), (ids["sampler"], "milestone:onboarding_completed", "01-01 00"),
        (ids["veteran"], "milestone:first_task", "02-01 10"), (ids["veteran"], "milestone:first_focus_session", "02-01 10"),
        (ids["veteran"], "milestone:first_rule", "03-01 10"), (ids["veteran"], "milestone:first_rescue", "04-05 10")}
    assert {r["status"] for r in rows} == {"backfilled"}

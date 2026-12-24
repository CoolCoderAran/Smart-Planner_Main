"""Failed and half-finished PostgreSQL work: a write that dies part way leaves nothing behind and
can be retried, the pooled connection always comes back, and a database that is down at start-up
or during a lazy migration never leaves the process in a broken state.

The failures are real: a trigger makes PostgreSQL itself reject one row in the middle of the
transaction (no mocked connections)."""
import copy
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone

import psycopg
import pytest
from psycopg_pool import PoolTimeout

import achievements
import ai
import ai_metrics
import config
import db
import syllabus_ingest
from engine_client import _UnixConnection
from support.fakes import completion
from support.samples import SYLLABUS_EXTRACTION

MARK = "REJECT-ME"
NOTHING = {"planner_tasks": 0, "events": 0, "ai_revisions": 0}


@pytest.fixture
def reject_rows(sql):
    """``reject_rows("events")``: PostgreSQL now refuses to write any row of that table whose title
    contains MARK. Returns a function that lifts the ban again."""
    def lift():
        sql("DROP FUNCTION IF EXISTS test_reject() CASCADE")

    def install(table):
        sql(f"""CREATE FUNCTION test_reject() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN
                    IF NEW.title LIKE '%{MARK}%' THEN RAISE EXCEPTION 'rejected by the test'; END IF;
                    RETURN NEW;
                END $$""")
        sql(f"CREATE TRIGGER test_reject BEFORE INSERT OR UPDATE ON {table} FOR EACH ROW EXECUTE FUNCTION test_reject()")
        return lift
    yield install
    lift()


@pytest.fixture
def stored(sql):
    """``stored(user_id)`` -> how many tasks, events and AI revisions the student has."""
    return lambda uid: {t: sql.scalar(f"SELECT COUNT(*) FROM {t} WHERE user_id = %s", uid) for t in NOTHING}


def soon(days):
    return (datetime.now(timezone.utc) + timedelta(days=days)).date().isoformat()


def block(title, hour, task_id=None):
    return {"task_id": task_id, "title": title, "date": "2030-01-05", "start_time": f"{hour:02d}:00",
            "end_time": f"{hour + 1:02d}:00"}


def chat_reply(message="Start with the essay."):
    return completion(parsed=ai.TerraReply(message=message, suggested_actions=[], proposed_schedule=[], proposed_tasks=None))


# --------------------------------------------------------------------------- all or nothing
@pytest.mark.allows_500
def test_accepting_tasks_adds_none_of_them_when_postgres_rejects_one(client, reject_rows, stored):
    reject_rows("planner_tasks")
    tasks = [{"title": "Read chapter 4"}, {"title": f"Essay {MARK}"}, {"title": "Flashcards"}]
    r = client.post("/planner/accept-proposal", json={"proposed_tasks": tasks})
    assert r.status_code == 500 and r.get_json()["code"] == "UNEXPECTED_ERROR"
    assert "rejected by the test" not in r.get_data(as_text=True)                       # no database text leaks out
    assert stored(client.user_id) == NOTHING
    assert client.post("/planner/accept-proposal", json={"proposed_tasks": tasks[:1]}).status_code == 201


@pytest.mark.allows_500
def test_a_chat_schedule_adds_no_blocks_when_a_later_one_fails(client, reject_rows, stored):
    lift = reject_rows("events")
    r = client.post("/api/calendar/apply-schedule", json={"blocks": [block("Essay", 9), block(MARK, 11)]})
    assert r.status_code == 500 and stored(client.user_id) == NOTHING                   # not even the valid first block
    lift()
    r = client.post("/api/calendar/apply-schedule", json={"blocks": [block("Essay", 9), block(MARK, 11)]})
    assert r.status_code == 201 and stored(client.user_id) == NOTHING | {"events": 2, "ai_revisions": 1}


@pytest.mark.allows_500
def test_a_rebalance_that_dies_while_writing_keeps_the_calendar_and_the_plan(client, seed, reject_rows, stored):
    for title in ("Essay", f"Lab {MARK}"):
        seed.task(client.user_id, title, due_date=soon(4), estimated_minutes=60)
    plan = client.post("/api/intelligence/rebalance", json={"time_budget_ms": 250}).get_json()
    lift = reject_rows("events")
    assert client.post("/api/intelligence/rebalance/apply", json={"proposal_id": plan["proposal_id"]}).status_code == 500
    assert stored(client.user_id) == NOTHING | {"planner_tasks": 2}
    lift()
    r = client.post("/api/intelligence/rebalance/apply", json={"proposal_id": plan["proposal_id"]})   # not used up
    assert r.status_code == 200 and r.get_json()["created"] == len(plan["options"][0]["blocks"])


@pytest.mark.allows_500
def test_a_syllabus_import_that_dies_part_way_imports_nothing_and_can_be_retried(client, use_ai, sql, reject_rows, stored):
    extraction = copy.deepcopy(SYLLABUS_EXTRACTION)
    extraction["items"][3]["title"] = f"Proposal {MARK}"
    use_ai(completion(parsed=syllabus_ingest.SyllabusExtraction.model_validate(extraction)))
    preview = client.post("/api/intelligence/ingest", json={"text": "Problem set 1 due Friday. Midterm in Week 3.",
                                                            "semester_start_date": "2026-01-12"}).get_json()
    lift = reject_rows("planner_tasks")
    assert client.post("/api/intelligence/ingest/apply", json={"proposal_id": preview["proposal_id"]}).status_code == 500
    assert stored(client.user_id) == NOTHING
    assert sql.scalar("SELECT COUNT(*) FROM task_dependencies WHERE user_id = %s", client.user_id) == 0
    lift()
    r = client.post("/api/intelligence/ingest/apply", json={"proposal_id": preview["proposal_id"]})
    assert r.status_code == 201 and len(r.get_json()["task_ids"]) == len(preview["items"])


@pytest.mark.allows_500
def test_an_undo_that_dies_part_way_changes_nothing_and_can_be_retried(client, sql, reject_rows):
    rev = client.post("/planner/accept-proposal", json={"proposed_tasks": [{"title": "Read"}, {"title": f"Lab {MARK}"}]}
                      ).get_json()["revision_id"]
    live = "SELECT COUNT(*) FROM planner_tasks WHERE user_id = %s AND is_deleted = 0"
    lift = reject_rows("planner_tasks")
    assert client.post(f"/api/intelligence/revisions/{rev}/undo", json={}).status_code == 500
    assert sql.scalar(live, client.user_id) == 2
    assert sql.scalar("SELECT status FROM ai_revisions WHERE id = %s", rev) == "applied"
    assert {i["state"] for i in sql("SELECT state FROM ai_revision_items WHERE revision_id = %s", rev)} == {"applied"}
    lift()
    assert client.post(f"/api/intelligence/revisions/{rev}/undo", json={}).status_code == 200
    assert sql.scalar(live, client.user_id) == 0


# --------------------------------------------------------------------------- connection pool
@pytest.mark.allows_500
def test_more_failed_requests_than_the_pool_has_connections_never_exhaust_it(client, reject_rows):
    reject_rows("planner_tasks")
    for _ in range(db.get_pool().max_size + 2):
        assert client.post("/planner/accept-proposal", json={"proposed_tasks": [{"title": MARK}]}).status_code == 500
    assert client.get("/planner/view").status_code == 200


def test_releasing_the_connection_early_discards_uncommitted_work_and_the_request_can_go_on(client, app, sql):
    with app.app_context():
        db.get_db().execute("INSERT INTO planner_tasks (user_id, title) VALUES (%s, 'never committed')", (client.user_id,))
        db.release_db()
        db.release_db()                                                                 # releasing twice is harmless
        assert db.get_db().execute("SELECT 1 AS ok").fetchone()["ok"] == 1
    assert sql.scalar("SELECT COUNT(*) FROM planner_tasks WHERE user_id = %s", client.user_id) == 0


def test_a_database_that_is_down_at_start_up_leaves_no_half_open_pool(monkeypatch):
    closed = []

    class Pool:
        down = True

        def __init__(self, **options):
            self.options = options

        def open(self, wait):
            if self.down:
                raise PoolTimeout("couldn't get a connection after 30.00 sec")

        def close(self):
            closed.append(self)

    monkeypatch.setattr(db, "_pool", None)
    monkeypatch.setattr(db, "ConnectionPool", Pool)
    with pytest.raises(PoolTimeout):
        db.get_pool()
    assert len(closed) == 1 and db._pool is None
    monkeypatch.setattr(Pool, "down", False)                                            # PostgreSQL is back
    pool = db.get_pool()
    assert db.get_pool() is pool and closed == [closed[0]] and pool is not closed[0]


def test_a_stopping_worker_does_not_wait_for_the_pools_threads(app, tmp_path):
    """They can't be joined at the very end of a process, so with every deploy each worker used to hang for 20 seconds."""
    server = subprocess.Popen([sys.executable, "-m", "gunicorn", "-k", "gthread", "--threads", "2", "-b", f"unix:{tmp_path}/web.sock", "app:app"],
                              cwd=os.path.dirname(db.__file__), stderr=subprocess.PIPE, text=True)
    try:
        assert any("Listening at" in line for line in server.stderr)
        browser = _UnixConnection(f"{tmp_path}/web.sock", timeout=60)
        browser.request("POST", "/login", "identifier=nobody&password=wrong", {"Content-Type": "application/x-www-form-urlencoded"})
        assert browser.getresponse().status == 302                         # it asked the database
        browser.close()
        server.terminate()
        log = server.communicate(timeout=60)[1]
        assert server.returncode == 0 and "Worker exiting" in log and "couldn't stop thread" not in log, log
    finally:
        server.kill()


@pytest.mark.parametrize("sizes", [{"min_size": 0}, {"min_size": 5, "max_size": 2}])
def test_impossible_pool_sizes_are_refused(sizes):
    with pytest.raises(ValueError, match="Pool sizes"):
        db.init_pool(**sizes)


def test_the_database_url_is_required_and_the_legacy_scheme_is_rewritten(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgres://u:p@host/name")                      # Render and Heroku still hand this out
    assert config.database_url() == "postgresql://u:p@host/name"
    monkeypatch.setenv("DATABASE_URL", "   ")
    with pytest.raises(RuntimeError, match="DATABASE_URL is required"):
        config.database_url()


# --------------------------------------------------------------------------- lazy migrations
@pytest.mark.parametrize("flag, check", [
    ("_auth_schema_ready", "_auth_schema_complete"), ("_onboarding_schema_ready", "_onboarding_schema_complete"),
    ("_calendar_schema_ready", "_calendar_schema_complete"), ("_intelligence_schema_ready", "_intelligence_schema_complete"),
    ("_sql_migrations_ready", "_applied_migrations"),
])
def test_a_lazy_migration_that_fails_is_logged_and_retried_by_the_next_request(client, monkeypatch, caplog, flag, check):
    def locked(_connection):
        raise psycopg.errors.LockNotAvailable("canceling statement due to lock timeout")
    monkeypatch.setattr(db, flag, False)
    with monkeypatch.context() as broken:
        broken.setattr(db, check, locked)
        assert client.get("/planner/view").status_code == 200                           # the page still answers
        assert getattr(db, flag) is False and "will retry" in caplog.text
    assert client.get("/planner/view").status_code == 200
    assert getattr(db, flag) is True


# --------------------------------------------------------------------------- side effects never undo or break the work
def test_an_achievement_failure_after_the_commit_keeps_the_accepted_task(client, stored, monkeypatch):
    def broken(_user_id):
        raise RuntimeError("achievements are down")
    monkeypatch.setattr(achievements, "check_achievements", broken)
    assert client.post("/planner/accept-proposal", json={"proposed_task": {"title": "Essay"}}).status_code == 201
    assert stored(client.user_id) == {"planner_tasks": 1, "events": 0, "ai_revisions": 1}


def test_a_metrics_row_that_cannot_be_written_never_breaks_the_answer(client, use_ai, monkeypatch, caplog):
    monkeypatch.setattr(ai_metrics, "_INSERT", ai_metrics._INSERT.replace("ai_request_metrics", "no_such_table"))
    use_ai(chat_reply())
    body = client.post("/api/ai/chat", json={"query": "What first?"}).get_json()
    assert body["message"] == "Start with the essay." and "Failed to write ai_request_metrics rows" in caplog.text
    assert len(client.get(f"/api/ai/threads/{body['thread_id']}/messages").get_json()["messages"]) == 2
    ai_metrics.log_request(client.user_id, "nightly-job", "ok")                         # outside a request: same promise
    assert "Failed to write ai_request_metrics row" in caplog.text


def test_metrics_outside_a_request_are_written_straight_away(make_user, sql):
    uid = make_user()
    ai_metrics.log_request(uid, "nightly-job", "ok", usage={"total_tokens": 7}, latency_ms=12)
    assert sql.one("SELECT endpoint, status, total_tokens, latency_ms FROM ai_request_metrics WHERE user_id = %s", uid) == {
        "endpoint": "nightly-job", "status": "ok", "total_tokens": 7, "latency_ms": 12}


def test_chat_still_answers_when_the_live_context_cannot_be_built(client, use_ai, monkeypatch):
    import terra_context

    def broken(_user_id, conn=None):
        conn.execute("SELECT no_such_column FROM planner_tasks")                        # aborts the transaction for real
    monkeypatch.setattr(terra_context, "build_terra_context", broken)
    fake = use_ai(chat_reply())
    r = client.post("/api/ai/chat", json={"query": "What first?"})
    assert r.status_code == 200 and r.get_json()["message"] == "Start with the essay."
    assert "LIVE CONTEXT" not in fake.calls[0]["messages"][0]["content"]


def test_a_request_that_outlives_the_pool_closes_its_connection_itself(app, monkeypatch):
    pool = db.get_pool()
    with app.app_context():
        connection = db.get_db()
        monkeypatch.setattr(db, "_pool", None)                                          # what close_pool() leaves when a worker stops
    assert connection.closed
    pool.putconn(connection)                                                            # (the other tests still need the pool to be complete)


# --------------------------------------------------------------------------- the database restarts under us
def hang_up_on(sql, connections):
    pids = [c.info.backend_pid for c in connections]
    with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as conn:
        conn.execute("SELECT pg_terminate_backend(pid, 5000) FROM unnest(%s::int[]) AS pid", (pids,))


def test_nobody_gets_an_error_after_the_database_restarted(client, sql):
    pool = db.get_pool()
    for connection in [pool.getconn() for _ in range(8)]:
        pool.putconn(connection)
    idle = list(pool._pool)
    assert len(idle) >= 8                       # looked at one by one, with the pool's pauses, that would take over a minute
    hang_up_on(sql, idle)
    assert [client.get("/api/settings").status_code for _ in range(3)] == [200, 200, 200]


def test_a_connection_lost_during_a_request_does_not_spoil_the_answer(app, sql, caplog):
    with app.app_context():
        db.get_db().execute("SELECT 1")
        hang_up_on(sql, [db.get_db()])
    assert "Lost a database connection" in caplog.text
    assert sql.scalar("SELECT 1") == 1

"""Schema migrations on real PostgreSQL.

* From scratch: an EMPTY database gets the base schema plus every versioned
  backend/migrations/*.sql in order; re-running is a no-op; every file is itself re-runnable.
* Constraints: CHECK / UNIQUE / FK-cascade rules reject bad rows.
* Lazy, lock-safe migrations (merged from the former intel_/mc1_/part4_migration_lock scripts):
  each scenario runs in a FRESH interpreter (the "schema ready" flags are per process) against
  its own scratch database, with a hard timeout, so a deadlock fails the test instead of hanging.
"""
import os
import subprocess
import sys
import textwrap

import psycopg
import pytest
from psycopg.rows import dict_row

import db

BACKEND = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "backend")
VERSIONS = [v for v, _ in db._migration_files()]


def connect(url):
    return psycopg.connect(url, row_factory=dict_row)


@pytest.fixture(scope="module")
def empty_db(scratch_database):
    return scratch_database("empty")


# --------------------------------------------------------------------------- from scratch
def test_migration_files_are_numbered_contiguously():
    assert VERSIONS == sorted(VERSIONS) and len(VERSIONS) >= 5
    assert [int(v[:4]) for v in VERSIONS] == list(range(1, len(VERSIONS) + 1))


def test_every_versioned_migration_applies_to_an_empty_database_in_order(empty_db):
    with connect(empty_db) as conn:
        assert conn.execute("SELECT count(*) AS n FROM pg_tables WHERE schemaname = 'public'").fetchone()["n"] == 0
        db._create_schema(conn)
        db.insert_achievements(conn)
        assert db.apply_sql_migrations(conn) == VERSIONS
        rows = conn.execute("SELECT version FROM schema_migrations ORDER BY version").fetchall()
        assert [r["version"] for r in rows] == VERSIONS


def test_rerunning_the_migrations_is_a_no_op(empty_db):
    with connect(empty_db) as conn:
        before = conn.execute("SELECT version, applied_at FROM schema_migrations ORDER BY version").fetchall()
        db._create_schema(conn)
        assert db.apply_sql_migrations(conn) == []
        assert conn.execute("SELECT version, applied_at FROM schema_migrations ORDER BY version").fetchall() == before


@pytest.mark.parametrize("version", VERSIONS)
def test_each_migration_file_is_itself_rerunnable(empty_db, version):
    path = dict(db._migration_files())[version]
    with connect(empty_db) as conn, open(path, encoding="utf-8") as fh:
        conn.execute(fh.read())          # IF NOT EXISTS / guarded DO blocks: a second run must not fail
        conn.rollback()


@pytest.mark.parametrize("table, columns", [
    ("symbolic_rules", {"id", "user_id", "name", "kind", "source_nl", "lisp_code", "is_active", "priority", "version", "updated_at",
                        "is_sample"}),
    ("planner_tasks", {"recurrence", "sort_order", "calibration_opt_out", "origin", "is_sample", "archived_at"}),
    ("user_velocity_profiles", {"scope_type", "scope_key", "multiplier", "sample_count"}),
    ("user_energy_curves", {"hour_bucket", "efficiency_score", "sample_count"}),
    ("fsrs_states", {"stability", "difficulty", "retrievability", "next_review_at", "last_rating", "reps", "lapses"}),
    ("risk_snapshots", {"user_id"}), ("rescue_proposals", {"user_id", "payload", "consumed_at"}),
    ("focus_sessions", {"pause_count", "est_minutes", "calibrated_minutes", "time_bucket", "extended_minutes",
                        "last_heartbeat_at", "client_active_seconds", "outcome", "is_sample"}),
    ("achievements", {"category", "track", "tier", "sort_order"}), ("user_achievements", {"seen_at"}),
    ("users", {"onboarding_completed", "study_mode", "has_sample_data", "email_verified", "newsletter_subscribed",
               "google_sub", "password_set", "session_version", "weekly_reset_week"}),
    ("user_feedback", {"id", "user_id", "kind", "message", "route", "created_at"}),
    ("password_reset_tokens", {"id", "user_id", "token_hash", "expires_at", "used_at", "created_at"}),
])
def test_the_migrated_schema_has_every_column(empty_db, table, columns):
    with connect(empty_db) as conn:
        have = {r["column_name"] for r in conn.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name = %s", (table,)).fetchall()}
    assert columns <= have, sorted(columns - have)


def test_onboarding_completed_is_not_null_default_false(empty_db):
    with connect(empty_db) as conn:
        d = conn.execute("""SELECT column_default, is_nullable FROM information_schema.columns
                            WHERE table_name = 'users' AND column_name = 'onboarding_completed'""").fetchone()
    assert d["is_nullable"] == "NO" and "false" in d["column_default"].lower()


def test_init_db_is_idempotent_through_the_public_entry_point(scratch_database):
    url = scratch_database("cli")
    code = (f"import sys, atexit; sys.path.insert(0, {BACKEND!r}); import db, app as a; atexit.register(db.close_pool)\n"
            "with a.app.app_context():\n    db.init_db(); db.init_db()\n"
            "with db.get_pool().connection() as c:\n"
            "    print(c.execute('SELECT count(*) AS n FROM schema_migrations').fetchone()['n'],"
            " c.execute('SELECT count(*) AS n FROM achievements').fetchone()['n'])")
    out = subprocess.run([sys.executable, "-c", code], env=dict(os.environ, DATABASE_URL=url), capture_output=True,
                         text=True, timeout=90)
    assert out.returncode == 0, out.stderr[-800:]
    migrations, achievements = map(int, out.stdout.split())
    assert migrations == len(VERSIONS) and achievements >= 50


def test_init_db_does_not_report_success_when_a_migration_failed(app, sql, monkeypatch, tmp_path):
    """The first request may shrug and try again later. The command a deployment runs has to stop it."""
    (tmp_path / "0998_fine.sql").write_text("CREATE TABLE half_done (id INT);")
    (tmp_path / "0999_broken.sql").write_text("ALTER TABLE no_such_table ADD COLUMN x INT;")
    monkeypatch.setattr(db, "_MIGRATIONS_DIR", str(tmp_path))
    result = app.test_cli_runner().invoke(args=["init-db"])
    assert result.exit_code != 0 and "no_such_table" in str(result.exception) and "initialized" not in result.output
    assert sql.scalar("SELECT to_regclass('half_done')") is None
    assert sql("SELECT version FROM schema_migrations WHERE version LIKE '099%%'") == []


def test_the_command_can_be_run_on_a_database_in_use(app, sql):
    def rows():
        return sql.one("SELECT (SELECT COUNT(*) FROM achievements) AS badges, (SELECT COUNT(*) FROM schema_migrations) AS migrations")
    before = rows()
    result = app.test_cli_runner().invoke(args=["init-db"])
    assert result.exit_code == 0 and "schema initialized" in result.output and rows() == before


def test_the_first_request_after_an_update_applies_what_the_new_version_brings(client, sql, monkeypatch):
    version, index = "0006_foreign_key_indexes", "idx_chat_messages_user"
    sql(f"DROP INDEX {index}")
    sql("DELETE FROM schema_migrations WHERE version = %s", version)
    monkeypatch.setattr(db, "_sql_migrations_ready", False)
    assert client.get("/planner/view").status_code == 200 and db._sql_migrations_ready
    assert sql.scalar("SELECT to_regclass(%s)::text", index) == index
    assert sql.scalar("SELECT COUNT(*) FROM schema_migrations WHERE version = %s", version) == 1


def test_two_processes_that_start_together_change_the_schema_one_after_the_other(app):
    seen, number = {}, 987654321

    def apply(connection):
        seen["gives up after"] = connection.execute("SHOW lock_timeout").fetchone()["lock_timeout"]
        with db.get_pool().connection() as other:
            seen["the other one could, too"] = other.execute("SELECT pg_try_advisory_xact_lock(%s) AS free", (number,)).fetchone()["free"]
    assert db._bring_up("something new", number, lambda _connection: False, apply) is True
    assert seen == {"gives up after": "5s", "the other one could, too": False}


def test_a_database_from_before_the_migrations_counts_as_having_none(scratch_database):
    with connect(scratch_database("bare")) as conn:
        assert db._applied_migrations(conn) == set()


# --------------------------------------------------------------------------- constraints (session database)
def _rejects(sql_text, *args):
    with db.get_pool().connection() as conn:
        with pytest.raises(psycopg.errors.IntegrityError):
            conn.execute(sql_text, args)
        conn.rollback()


@pytest.mark.parametrize("column, value", [("name", "Bad_Name"), ("kind", "medium"), ("priority", 500), ("lisp_code", "")])
def test_symbolic_rules_constraints(make_user, column, value):
    row = {"name": "ok-name", "kind": "hard", "priority": 0, "lisp_code": "(defrule ok-name :hard (task) t)"}
    row[column] = value
    _rejects("INSERT INTO symbolic_rules (user_id, name, kind, priority, lisp_code) VALUES (%s, %s, %s, %s, %s)",
             make_user(), row["name"], row["kind"], row["priority"], row["lisp_code"])


def test_rule_names_are_unique_per_student(make_user, sql):
    uid = make_user()
    sql("INSERT INTO symbolic_rules (user_id, name, kind, lisp_code) VALUES (%s, 'dup', 'hard', 't')", uid)
    _rejects("INSERT INTO symbolic_rules (user_id, name, kind, lisp_code) VALUES (%s, 'dup', 'soft', 't')", uid)
    sql("INSERT INTO symbolic_rules (user_id, name, kind, lisp_code) VALUES (%s, 'dup', 'hard', 't')", make_user())


@pytest.mark.parametrize("sql_text, args", [
    ("INSERT INTO users (username, email, password_hash, study_mode) VALUES ('bm', 'bm@syllabix.test', 'x', 'nonsense')", ()),
    ("INSERT INTO user_energy_curves (user_id, hour_bucket, efficiency_score) VALUES ({uid}, 24, 0.5)", ()),
    ("INSERT INTO user_energy_curves (user_id, hour_bucket, efficiency_score) VALUES ({uid}, 3, 1.5)", ()),
    ("INSERT INTO user_velocity_profiles (user_id, scope_type, scope_key, multiplier) VALUES ({uid}, 'planet', 'x', 1)", ()),
    ("INSERT INTO user_velocity_profiles (user_id, scope_type, scope_key, multiplier) VALUES ({uid}, 'global', '*', 0)", ()),
    ("INSERT INTO planner_tasks (user_id, title, recurrence) VALUES ({uid}, 'x', 'every tuesday')", ()),
    ("INSERT INTO focus_sessions (user_id, status, outcome) VALUES ({uid}, 'completed', 'exploded')", ()),
])
def test_check_constraints_reject_bad_rows(make_user, sql_text, args):
    _rejects(sql_text.format(uid=make_user()), *args)


def test_fsrs_state_bounds_and_one_state_per_task(make_user, seed, sql):
    uid = make_user()
    tid = seed.task(uid, "Bio")
    _rejects("INSERT INTO fsrs_states (user_id, task_id, difficulty) VALUES (%s, %s, 11)", uid, tid)
    _rejects("INSERT INTO fsrs_states (user_id, task_id, last_rating) VALUES (%s, %s, 5)", uid, tid)
    sql("INSERT INTO fsrs_states (user_id, task_id) VALUES (%s, %s)", uid, tid)
    _rejects("INSERT INTO fsrs_states (user_id, task_id) VALUES (%s, %s)", uid, tid)


def test_deleting_an_account_cascades_to_everything_it_owns(make_user, seed, sql):
    uid = make_user()
    tid = seed.task(uid, "Essay")
    seed.event(uid, "Study", "2030-01-01 10:00:00", "2030-01-01 11:00:00", planner_task_id=tid)
    seed.focus_session(uid, task_id=tid, duration_minutes=25)
    sql("INSERT INTO symbolic_rules (user_id, name, kind, lisp_code) VALUES (%s, 'r', 'hard', 't')", uid)
    sql("INSERT INTO fsrs_states (user_id, task_id) VALUES (%s, %s)", uid, tid)
    sql("DELETE FROM users WHERE id = %s", uid)
    for table in ("planner_tasks", "events", "focus_sessions", "symbolic_rules", "fsrs_states"):
        assert sql.scalar(f"SELECT count(*) FROM {table} WHERE user_id = %s", uid) == 0, table


# --------------------------------------------------------------------------- lazy, lock-safe migrations
PRELUDE = f"""
import sys, time, atexit
sys.path.insert(0, {BACKEND!r})
import db, app as appmod
atexit.register(db.close_pool)              # otherwise each process waits ~20 s for pool threads at exit
a = appmod.app
def user(email="lock@syllabix.test", verified=True):
    with db.get_pool().connection() as c:
        c.execute("DELETE FROM users WHERE email = %s", (email,))
        return c.execute("INSERT INTO users (username,email,password_hash,timezone,onboarding_completed,email_verified) "
                         "VALUES (%s,%s,'x','UTC',TRUE,%s) RETURNING id", (email.split("@")[0], email, verified)).fetchone()["id"]
def client(uid):
    cl = a.test_client()
    with cl.session_transaction() as s: s.update(user_id=uid, username="lock", sv=0, csrf_token="T")
    return cl
def strip_onboarding():
    with db.get_pool().connection() as c:
        for col in ("onboarding_completed", "study_mode", "has_sample_data"): c.execute(f"ALTER TABLE users DROP COLUMN IF EXISTS {{col}}")
        for t in ("planner_tasks", "events", "focus_sessions"): c.execute(f"ALTER TABLE {{t}} DROP COLUMN IF EXISTS is_sample")
        c.execute("DELETE FROM users WHERE email LIKE '%@lock.test'")
        c.execute("INSERT INTO users (username,email,password_hash) VALUES ('lockold','old@lock.test','x')")
with a.app_context(): db.init_db()
"""


@pytest.fixture(scope="module")
def lock_db(scratch_database):
    return scratch_database("locks")


def run_fresh(lock_db, body, timeout=60):
    env = dict(os.environ, DATABASE_URL=lock_db, SECRET_KEY="t", EMAIL_SEND_SYNC="1")
    env.pop("OPENAI_API_KEY", None)
    try:
        out = subprocess.run([sys.executable, "-c", PRELUDE + textwrap.dedent(body)], env=env, capture_output=True,
                             text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        pytest.fail("the fresh process hung (deadlock?)")
    assert out.returncode == 0, out.stdout[-400:] + out.stderr[-800:]
    return out.stdout


def value_after(out, label):
    return float(out.split(label)[1].split()[0])


@pytest.mark.parametrize("path", ["/calendar", "/dashboard"])
def test_a_fresh_workers_first_request_never_deadlocks_on_lazy_migrations(lock_db, path):
    """Regression: the auth/onboarding/calendar migrations used to ALTER TABLE on a second
    connection while the request's own connection held a lock on `users` (the unverified-email
    banner is the code path that deadlocked)."""
    out = run_fresh(lock_db, f"""
        uid = user("lock2@syllabix.test", verified=False); cl = client(uid)
        r = cl.get("{path}")
        print("status", r.status_code, "banner", b'id="spvb"' in r.data)
    """)
    assert "status 200" in out and "banner True" in out


def test_the_first_request_marks_the_intelligence_schema_ready(lock_db):
    out = run_fresh(lock_db, """
        cl = client(user()); r = cl.get("/ai")
        print("status", r.status_code, "ready", db._intelligence_schema_ready)
    """)
    assert "status 200" in out and "ready True" in out


@pytest.mark.parametrize("flag, ensure, table", [
    ("_onboarding_schema_ready", "ensure_onboarding_schema", "users"),
    ("_intelligence_schema_ready", "ensure_intelligence_schema", "planner_tasks"),
    ("_auth_schema_ready", "ensure_auth_schema", "users"),
    ("_calendar_schema_ready", "ensure_calendar_schema", "events"),
])
def test_steady_state_check_is_lock_free_while_the_request_holds_a_lock(lock_db, flag, ensure, table):
    out = run_fresh(lock_db, f"""
        db.{flag} = False
        with a.app_context():
            conn = db.get_db(); conn.execute("SELECT 1 FROM {table} LIMIT 1")      # request holds ACCESS SHARE
            t = time.time(); db.{ensure}()
            print("elapsed", round(time.time() - t, 3), "ready", db.{flag})
            conn.rollback()
    """)
    assert "ready True" in out and value_after(out, "elapsed") < 1.0


@pytest.mark.parametrize("strip, flag, ensure, table, check", [
    ("""with db.get_pool().connection() as c:
            for col in ("email_verified", "newsletter_subscribed", "google_sub", "password_set"):
                c.execute(f"ALTER TABLE users DROP COLUMN IF EXISTS {col}")""",
     "_auth_schema_ready", "ensure_auth_schema", "users", "email_verified"),
    ("strip_onboarding()", "_onboarding_schema_ready", "ensure_onboarding_schema", "users", "onboarding_completed"),
    ("""with db.get_pool().connection() as c:
            c.execute("ALTER TABLE planner_tasks DROP COLUMN IF EXISTS origin")""",
     "_intelligence_schema_ready", "ensure_intelligence_schema", "planner_tasks", "origin"),
], ids=["auth", "onboarding", "intelligence"])
def test_a_contended_migration_fails_fast_then_applies_on_retry_keeping_rows(lock_db, strip, flag, ensure, table, check):
    out = run_fresh(lock_db, f"""
        uid = user()
        with db.get_pool().connection() as c:
            tid = c.execute("INSERT INTO planner_tasks (user_id, title) VALUES (%s, 'keep me') RETURNING id", (uid,)).fetchone()["id"]
        {strip}
        db.{flag} = False
        with a.app_context():
            conn = db.get_db(); conn.execute("SELECT 1 FROM {table} LIMIT 1")      # the request now holds a lock
            t = time.time(); db.{ensure}()
            print("gave up after", round(time.time() - t, 1), "ready", db.{flag})
            conn.rollback()
        db.{ensure}()
        with db.get_pool().connection() as c:
            has = c.execute("SELECT 1 FROM information_schema.columns WHERE table_name = '{table}' AND column_name = '{check}'").fetchone()
            row = c.execute("SELECT title FROM planner_tasks WHERE id = %s", (tid,)).fetchone()
        print("retry ready", db.{flag}, "column", bool(has), "row", row["title"])
    """, timeout=90)
    assert "ready False" in out and value_after(out, "gave up after") < 9          # lock_timeout ~5 s, not a hang
    assert "retry ready True column True row keep me" in out


def test_the_intelligence_migration_backfills_existing_rows_as_manual(lock_db):
    out = run_fresh(lock_db, """
        uid = user()
        with db.get_pool().connection() as c:
            tid = c.execute("INSERT INTO planner_tasks (user_id, title) VALUES (%s, 'old task') RETURNING id", (uid,)).fetchone()["id"]
            c.execute("ALTER TABLE planner_tasks DROP COLUMN IF EXISTS origin")
        db._intelligence_schema_ready = False
        db.ensure_intelligence_schema()
        with db.get_pool().connection() as c:
            print("origin", c.execute("SELECT origin FROM planner_tasks WHERE id = %s", (tid,)).fetchone()["origin"])
    """)
    assert "origin manual" in out


def test_first_deploy_on_an_old_schema_backfills_existing_accounts(lock_db):
    """Old schema + first request GET /dashboard: the migration runs before the request uses the
    database, and accounts that existed before onboarding are marked onboarding_completed."""
    out = run_fresh(lock_db, """
        strip_onboarding(); db._onboarding_schema_ready = False
        with db.get_pool().connection() as cn:
            cn.execute("INSERT INTO users (username,email,password_hash) VALUES ('lockuser2','user2@lock.test','x')")
            uid = cn.execute("SELECT id FROM users WHERE email = 'user2@lock.test'").fetchone()["id"]
        r = client(uid).get("/dashboard")
        print("status", r.status_code, "flag", db._onboarding_schema_ready)
        with db.get_pool().connection() as cn:
            rows = cn.execute("SELECT email, onboarding_completed o FROM users WHERE email LIKE '%@lock.test' ORDER BY email").fetchall()
        print("rows", [(x["email"], x["o"]) for x in rows])
        db._onboarding_schema_ready = False; db.ensure_onboarding_schema()          # idempotent
        with db.get_pool().connection() as cn:
            print("again", cn.execute("SELECT onboarding_completed o FROM users WHERE email = 'old@lock.test'").fetchone()["o"])
    """)
    assert "status 200" in out and "flag True" in out
    assert "('old@lock.test', True)" in out and "('user2@lock.test', True)" in out and "again True" in out


def test_signup_on_a_database_missing_the_auth_columns_migrates_lazily(lock_db):
    out = run_fresh(lock_db, """
        with db.get_pool().connection() as c:
            for col in ("email_verified", "newsletter_subscribed", "google_sub", "password_set"):
                c.execute(f"ALTER TABLE users DROP COLUMN IF EXISTS {col}")
            c.execute("DELETE FROM users WHERE email = 'lazy@lock.test'"); c.execute("DELETE FROM auth_throttle")
        db._auth_schema_ready = False
        cl = a.test_client(); cl.get("/signup")
        with cl.session_transaction() as s: tok = s["csrf_token"]
        r = cl.post("/signup", data={"email": "lazy@lock.test", "password": "Str0ng-Passw0rd!"},
                    headers={"X-CSRF-Token": tok, "X-Requested-With": "XMLHttpRequest"})
        with db.get_pool().connection() as c:
            row = c.execute("SELECT email_verified, newsletter_subscribed FROM users WHERE email = 'lazy@lock.test'").fetchone()
        print("status", r.status_code, "verified", row["email_verified"], "news", row["newsletter_subscribed"])
    """)
    assert "status 200 verified False news False" in out


def test_every_foreign_key_can_be_checked_without_reading_the_whole_table(sql):
    """PostgreSQL indexes only the side that is referred to. Deleting a row then reads the whole other
    table, once per row, unless an index there starts with the referring column."""
    missing = sql("""SELECT c.conrelid::regclass::text AS table, a.attname AS column
                       FROM pg_constraint c JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = c.conkey[1]
                      WHERE c.contype = 'f' AND c.confrelid <> 'achievements'::regclass     -- nobody deletes those
                        AND NOT EXISTS (SELECT 1 FROM pg_index i
                                         WHERE i.indrelid = c.conrelid AND i.indkey[0] = c.conkey[1]
                                           AND (i.indpred IS NULL OR pg_get_expr(i.indpred, i.indrelid)
                                                                     = format('(%I IS NOT NULL)', a.attname)))""")
    assert missing == []


def test_signing_in_finds_the_address_by_index(sql):
    assert sql.scalar("SELECT COUNT(*) FROM pg_indexes WHERE tablename = 'users' AND indexdef LIKE '%(lower(email))'") == 1


# --------------------------------------------------------------------------- 0012: what two faults of the calendar left behind
def test_tasks_made_of_google_events_go_out_of_sight_unless_somebody_used_them(make_user, seed, sql):
    uid = make_user()

    def imported(title, **columns):
        task = seed.task(uid, title, subject="Google Calendar", **columns)
        seed.event(uid, title, "2030-01-01 10:00:00", "2030-01-01 11:00:00", planner_task_id=task, source="google")
        return task
    untouched = {imported("Chemistry class"), imported("Lena's birthday")}
    kept = {name: imported(name, **columns) for name, columns in (("done", {"completed": 1}), ("edited", {}), ("steps", {}), ("studied", {}),
                                                                   ("memory", {}), ("waits", {}), ("needed", {}))}
    sql("UPDATE planner_tasks SET updated_at = updated_at + interval '1 minute' WHERE id = %s", kept["edited"])
    seed.task(uid, "A step", parent_id=kept["steps"])
    seed.focus_session(uid, task_id=kept["studied"], duration_minutes=25)
    sql("INSERT INTO fsrs_states (user_id, task_id) VALUES (%s, %s)", uid, kept["memory"])
    sql("INSERT INTO task_dependencies (user_id, task_id, depends_on_task_id) VALUES (%s, %s, %s)", uid, kept["waits"], kept["needed"])
    own = seed.task(uid, "My own", subject="Google Calendar")                                 # typed by hand, with that course
    linked = seed.task(uid, "Lab report", subject="Chemistry")
    seed.event(uid, "Lab", "2030-01-01 10:00:00", "2030-01-01 11:00:00", planner_task_id=linked, source="google")
    for _ in range(2):
        _run_migration("0012_calendar_repairs")
        assert {r["id"] for r in sql("SELECT id FROM planner_tasks WHERE user_id = %s AND is_deleted = 1", uid)} == untouched
    assert {own, linked, *kept.values()} <= {r["id"] for r in sql("SELECT id FROM planner_tasks WHERE user_id = %s AND is_deleted = 0", uid)}


def test_uploaded_calendars_that_were_called_broken_are_fine_again(make_user, sql):
    uid = make_user()
    for key, link in (("file", None), ("link", "v1:secret")):
        sql.insert("calendar_connections", user_id=uid, provider="ics", external_calendar_id=key, source_url_enc=link, status="error",
                   last_error="This calendar has no link to refresh from.")
    _run_migration("0012_calendar_repairs")
    assert sql("SELECT external_calendar_id AS key, status, last_error IS NULL AS fine FROM calendar_connections WHERE user_id = %s ORDER BY id", uid) == [
        {"key": "file", "status": "connected", "fine": True}, {"key": "link", "status": "error", "fine": False}]


def _run_migration(version):
    with db.get_pool().connection() as conn, open(dict(db._migration_files())[version], encoding="utf-8") as script:
        conn.execute(script.read())

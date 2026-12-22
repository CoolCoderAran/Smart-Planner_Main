"""Focus Mode over HTTP + PostgreSQL. One student's session moves through its whole life cycle
(the ordered class below): start snapshots telemetry, pauses are counted, the cockpit context
(Next Up queue, why-now reasons, FSRS previews), heartbeat clamps the tab's active time, +15m
extend and 15-minutes-past-the-slot overrun drift, the Minimal Churn shift through the revision
log (and its Undo), completion credit and the check-in (done / progress / follow-up, FSRS
rating, reflection into the task notes, velocity before/after). Then: abandon, general focus,
flowtime and the forgotten-stopwatch clamp."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import focus
import focus_cockpit
from support.clock import noon_zone

NOW, HERE = datetime.now(timezone.utc), noon_zone()


def utc(dt):
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def test_the_page_renders_the_cockpit_and_keeps_the_legacy_hooks(client):
    page = client.raw.get("/focus").get_data(as_text=True)
    for i in ("focusCockpit", "timerDisplay", "btnPrimary", "btnPause", "btnEnd", "modeSelect", "taskSelect", "fxComplete",
              "fxPlus5", "fxDrift", "fxCtx", "fxCheckin", "todayMinutes", "sessionHistoryBody", "brainDumpNotes", "audioRain"):
        assert f'id="{i}"' in page, i
    assert client.raw.get("/study").status_code == 200


@pytest.fixture(scope="module")
def life(make_client, seed, sql):
    c = make_client(HERE)                              # blocks "in 10 minutes" must still be today for this student
    uid = c.user_id
    calc = seed.task(uid, "Calc PS 7", estimated_minutes=45, priority=1, subject="Calc",
                     due_date=(NOW + timedelta(days=2)).date().isoformat())
    lab = seed.task(uid, "Lab report", estimated_minutes=60, due_date=(NOW + timedelta(days=3)).date().isoformat())
    sql("INSERT INTO task_dependencies (user_id, task_id, depends_on_task_id) VALUES (%s, %s, %s)", uid, lab, calc)
    sub = seed.task(uid, "Problems 1-5", estimated_minutes=15, parent_id=calc)
    return SimpleNamespace(c=c, uid=uid, calc=calc, lab=lab, sub=sub, sid=None, lab_block=None)


class TestOneSessionsLifeCycle:
    def test_start_snapshots_estimate_calibration_and_time_bucket(self, life):
        r = life.c.post("/focus/start", json={"task_id": life.calc, "mode": "countdown", "planned_minutes": 45})
        start = r.get_json()
        assert r.status_code == 200 and start["est_minutes"] == 45 and start["calibrated_minutes"] == 45
        assert start["time_bucket"] in ("morning", "afternoon", "evening", "night")
        life.sid = start["session_id"]

    def test_pauses_are_counted_and_restored(self, life, sql):
        for _ in range(2):
            life.c.post("/focus/pause", json={"session_id": life.sid})
            life.c.post("/focus/resume", json={"session_id": life.sid})
        assert sql.scalar("SELECT pause_count FROM focus_sessions WHERE id = %s", life.sid) == 2
        act = life.c.get("/focus/active").get_json()["active"]
        assert act["pause_count"] == 2 and act["calibrated_minutes"] == 45

    def test_the_cockpit_context(self, life, seed, make_client):
        seed.event(life.uid, "Study: Calc PS 7", utc(NOW - timedelta(minutes=10)), utc(NOW + timedelta(minutes=40)),
                   source="ai", planner_task_id=life.calc)
        seed.event(life.uid, "Study: Lab report", utc(NOW + timedelta(minutes=50)), utc(NOW + timedelta(minutes=100)),
                   source="ai", planner_task_id=life.lab)
        ctx = life.c.get(f"/focus/cockpit?task_id={life.calc}").get_json()
        assert [x["task_id"] for x in ctx["queue"][:2]] == [life.calc, life.lab]          # MCTS blocks first
        assert ctx["queue"][0]["live"] and ctx["queue"][0]["source"] == "mcts"
        t = ctx["task"]
        assert t["subtasks"][0]["id"] == life.sub and t["calibration"]["estimate"] == 45
        assert "applied_minutes" in t["calibration"]
        assert any(x.startswith("Scheduled block until") for x in t["why"]["chips"]) and "Unlocks Lab report" in t["why"]["chips"]
        assert t["why"]["headline"]
        assert t["memory"]["rate"] is False and t["memory"]["preview"]["again"]["days"] < t["memory"]["preview"]["easy"]["days"]
        assert make_client().get(f"/focus/cockpit?task_id={life.calc}").status_code == 404
        assert life.c.get("/focus/cockpit").get_json()["task"] is None

    def test_heartbeat_clamps_the_tabs_active_time(self, life, sql):
        hb = life.c.post("/focus/heartbeat", json={"session_id": life.sid, "active_seconds": 99999}).get_json()
        row = sql.one("SELECT last_heartbeat_at, client_active_seconds FROM focus_sessions WHERE id = %s", life.sid)
        assert hb["success"] and row["last_heartbeat_at"] is not None
        assert row["client_active_seconds"] <= hb["server_elapsed_seconds"] + 5
        assert hb["drift"] and hb["drift"]["drift"] is False                               # still inside the slot

    def test_extend_adds_time_and_runs_the_drift_check(self, life):
        ext = life.c.post("/focus/extend", json={"session_id": life.sid, "minutes": 15}).get_json()
        assert ext["planned_minutes"] == 60 and ext["extended_minutes"] == 15 and ext["drift"]["reason"] == "extended"
        for bad in (0, -5, 500, "x", None):
            assert life.c.post("/focus/extend", json={"session_id": life.sid, "minutes": bad}).status_code == 400

    def test_15_minutes_past_the_slot_is_an_overrun_naming_the_next_block(self, life, sql):
        # Rewind: the session started 75 min ago in a slot that ended 20 min ago; Lab report starts in 10 min.
        sql("UPDATE focus_sessions SET started_at = %s, total_paused_seconds = 0 WHERE id = %s", utc(NOW - timedelta(minutes=75)), life.sid)
        sql("UPDATE events SET start_time = %s, end_time = %s WHERE user_id = %s AND planner_task_id = %s",
            utc(NOW - timedelta(minutes=75)), utc(NOW - timedelta(minutes=20)), life.uid, life.calc)
        sql("UPDATE events SET start_time = %s, end_time = %s WHERE user_id = %s AND planner_task_id = %s",
            utc(NOW + timedelta(minutes=10)), utc(NOW + timedelta(minutes=60)), life.uid, life.lab)
        d = life.c.get(f"/focus/drift?session_id={life.sid}").get_json()
        assert d["drift"] and d["reason"] == "overrun" and d["overrun_minutes"] >= 19 and d["can_shift"]
        assert d["conflict"]["title"] == "Lab report" and d["message"].startswith("Overruns your ")
        life.lab_block = sql.one("SELECT id, start_time FROM events WHERE user_id = %s AND planner_task_id = %s AND is_deleted = 0",
                                 life.uid, life.lab)

    def test_shift_applies_minimal_churn_as_one_undoable_revision(self, life, sql, make_client):
        s = life.c.post("/focus/drift/shift", json={"session_id": life.sid})
        shift = s.get_json()
        assert s.status_code == 200 and shift["revision_id"] and shift["shifted"][0]["title"] == "Lab report" and shift["moved"] >= 1
        after = sql.one("SELECT start_time FROM events WHERE id = %s AND is_deleted = 0", life.lab_block["id"])
        busy_until = datetime.fromisoformat(shift.get("busy_until", NOW.isoformat()))
        assert after is not None and datetime.fromisoformat(str(after["start_time"])).replace(tzinfo=timezone.utc) \
            >= busy_until.astimezone(timezone.utc).replace(second=0, microsecond=0)
        assert sql.scalar("SELECT summary FROM ai_revisions WHERE id = %s", shift["revision_id"]).startswith("Shifted")
        u = life.c.post(f"/api/intelligence/revisions/{shift['revision_id']}/undo", json={})
        assert u.status_code == 200
        assert sql.scalar("SELECT start_time FROM events WHERE id = %s", life.lab_block["id"]) == life.lab_block["start_time"]
        assert make_client().post("/focus/drift/shift", json={"session_id": life.sid}).status_code == 404

    def test_completion_credits_the_tabs_own_active_time(self, life):
        assert life.c.post("/focus/checkin", json={"session_id": life.sid, "outcome": "done"}).status_code == 409
        done = life.c.post("/focus/complete", json={"session_id": life.sid, "client_active_seconds": 50 * 60}).get_json()
        assert done["minutes"] == 50                                                         # lower than the wall clock

    def test_check_in_done_completes_the_family_and_files_the_reflection(self, life, sql):
        ck = life.c.post("/focus/checkin", json={"session_id": life.sid, "outcome": "done",
                                                 "reflection": "  Stuck on   #4 limits  "}).get_json()
        task = sql.one("SELECT completed, notes FROM planner_tasks WHERE id = %s", life.calc)
        assert ck["task_completed"] and task["completed"] == 1
        assert sql.scalar("SELECT completed FROM planner_tasks WHERE id = %s", life.sub) == 1
        assert "Stuck on #4 limits" in (task["notes"] or "") and task["notes"].startswith("[Focus ")
        row = sql.one("SELECT outcome, note FROM focus_sessions WHERE id = %s", life.sid)
        assert row == {"outcome": "done", "note": "Stuck on #4 limits"}
        assert ck["velocity"]["before"] and ck["velocity"]["after"] and ck["velocity"]["after"]["samples"] >= 1
        assert life.c.post("/focus/checkin", json={"session_id": life.sid, "outcome": "done"}).status_code == 409


# --------------------------------------------------------------------------- FSRS rating + follow-up
def test_a_quiz_session_rates_recall_and_adds_a_follow_up(client, seed, sql):
    quiz = seed.task(client.user_id, "Bio quiz flashcards", estimated_minutes=30)
    sid = client.post("/focus/start", json={"task_id": quiz, "mode": "pomodoro", "planned_minutes": 25}).get_json()["session_id"]
    mem = client.get(f"/focus/cockpit?task_id={quiz}").get_json()["task"]["memory"]
    assert mem["rate"] and mem["suggested"] and mem["preview"]["good"]["label"]
    client.post("/focus/complete", json={"session_id": sid})
    assert client.post("/focus/checkin", json={"session_id": sid, "outcome": "progress", "rating": "meh"}).status_code == 400
    ck = client.post("/focus/checkin", json={"session_id": sid, "outcome": "followup", "rating": "good",
                                             "followup_title": "Redo cell cycle cards"}).get_json()
    state = sql.one("SELECT reps, last_rating, next_review_at FROM fsrs_states WHERE task_id = %s", quiz)
    assert state and state["reps"] == 1 and state["last_rating"] == 3 and ck["review"]["label"] == mem["preview"]["good"]["label"]
    follow = sql.one("SELECT title, completed FROM planner_tasks WHERE id = %s", ck["followup"]["id"])
    assert follow == {"title": "Redo cell cycle cards", "completed": 0} and ck["task_completed"]


# --------------------------------------------------------------------------- flowtime, progress, abandon, general focus
def test_flowtime_has_no_planned_end_and_a_forgotten_stopwatch_is_clamped(client, seed, sql):
    essay = seed.task(client.user_id, "History essay", estimated_minutes=90)
    sid = client.post("/focus/start", json={"task_id": essay, "mode": "flowtime", "planned_minutes": 90}).get_json()["session_id"]
    assert sql.one("SELECT planned_minutes, mode FROM focus_sessions WHERE id = %s", sid) == {"planned_minutes": None, "mode": "flowtime"}
    assert client.post("/focus/extend", json={"session_id": sid, "minutes": 5}).status_code == 409
    sql("UPDATE focus_sessions SET started_at = %s WHERE id = %s", utc(NOW - timedelta(hours=9)), sid)
    calibrated = sql.scalar("SELECT calibrated_minutes FROM focus_sessions WHERE id = %s", sid)
    flow = client.post("/focus/complete", json={"session_id": sid}).get_json()
    assert calibrated and flow["minutes"] == max(180, 3 * calibrated) < 9 * 60
    ck = client.post("/focus/checkin", json={"session_id": sid, "outcome": "progress"}).get_json()
    assert not ck["task_completed"] and sql.scalar("SELECT completed FROM planner_tasks WHERE id = %s", essay) == 0


def test_abandon_folds_in_an_open_pause(client, seed, sql):
    essay = seed.task(client.user_id, "History essay", estimated_minutes=90)
    sid = client.post("/focus/start", json={"task_id": essay, "planned_minutes": 25}).get_json()["session_id"]
    client.post("/focus/pause", json={"session_id": sid})
    client.post("/focus/abandon", json={"session_id": sid})
    assert sql.one("SELECT status, outcome, pause_count, paused_at FROM focus_sessions WHERE id = %s", sid) == {
        "status": "abandoned", "outcome": "abandoned", "pause_count": 1, "paused_at": None}


def test_general_focus_check_in(client):
    sid = client.post("/focus/start", json={}).get_json()["session_id"]
    client.post("/focus/complete", json={"session_id": sid})
    assert client.post("/focus/checkin", json={"session_id": sid, "outcome": "done"}).status_code == 409   # done needs a task
    assert client.post("/focus/checkin", json={"session_id": sid, "outcome": "progress"}).status_code == 200


def test_the_energy_curve_is_refreshed_by_completed_and_abandoned_sessions(client, seed, sql):
    def samples():
        return sql.scalar("SELECT COALESCE(SUM(sample_count), 0) FROM user_energy_curves WHERE user_id = %s", client.user_id)
    seen = [samples()]
    for ending in ("/focus/complete", "/focus/abandon", "/focus/complete"):
        t = seed.task(client.user_id, "Practice", estimated_minutes=30)
        s = client.post("/focus/start", json={"task_id": t, "planned_minutes": 25}).get_json()["session_id"]
        sql("UPDATE focus_sessions SET started_at = %s WHERE id = %s", utc(datetime.now(timezone.utc) - timedelta(minutes=20)), s)
        client.post(ending, json={"session_id": s})
        seen.append(samples())
    assert seen == sorted(seen) and seen[-1] >= seen[0] + 3, seen


def test_another_student_can_never_touch_my_session(client, make_client, sql):
    sid = client.post("/focus/start", json={"planned_minutes": 25}).get_json()["session_id"]
    other = make_client()
    other_sid = other.post("/focus/start", json={}).get_json()["session_id"]          # they have their own session too
    for path in ("/focus/pause", "/focus/resume", "/focus/heartbeat", "/focus/extend", "/focus/complete", "/focus/abandon"):
        r = other.post(path, json={"session_id": sid, "minutes": 5})
        assert r.status_code in (200, 400, 404, 409), path
        mine = sql.one("SELECT status, pause_count, paused_at, extended_minutes FROM focus_sessions WHERE id = %s", sid)
        assert mine == {"status": "active", "pause_count": 0, "paused_at": None, "extended_minutes": 0}, path
    assert other.get(f"/focus/drift?session_id={sid}").status_code == 404
    assert other.post("/focus/checkin", json={"session_id": sid, "outcome": "progress"}).status_code in (404, 409)
    assert client.post("/focus/complete", json={"session_id": sid}).status_code == 200
    assert sql.scalar("SELECT status FROM focus_sessions WHERE id = %s", other_sid) in ("active", "completed", "abandoned")


@pytest.mark.parametrize("planned", [-5, 0, 601, "abc", 10_000])
def test_out_of_range_planned_minutes_never_reach_the_credit(client, sql, planned):
    sid = client.post("/focus/start", json={"planned_minutes": planned}).get_json()["session_id"]
    assert sql.scalar("SELECT planned_minutes FROM focus_sessions WHERE id = %s", sid) is None
    done = client.post("/focus/complete", json={"session_id": sid}).get_json()
    assert done["minutes"] >= 1


# --------------------------------------------------------------------------- races + graceful degradation
class _BeforeInsert:
    """Connection proxy: runs ``hook`` once, just before the request's first INSERT INTO ``table``."""
    def __init__(self, conn, table, hook):
        self._conn, self._table, self._hook = conn, table, hook

    def execute(self, query, *args, **kwargs):
        if f"INSERT INTO {self._table}" in str(query):
            self._hook()
        return self._conn.execute(query, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._conn, name)


def test_two_tabs_starting_at_the_same_instant_get_exactly_one_session(client, sql, monkeypatch):
    import db
    real, rival = db.get_db, []

    def other_tab():                     # lands after this request's "already active?" check, before its INSERT
        if not rival:
            rival.append(sql.insert("focus_sessions", user_id=client.user_id, status="active", mode="pomodoro",
                                    duration_minutes=0, started_at=utc(datetime.now(timezone.utc))))
    monkeypatch.setattr(db, "get_db", lambda: _BeforeInsert(real(), "focus_sessions", other_tab))
    r = client.post("/focus/start", json={"planned_minutes": 25})
    assert (r.status_code, r.get_json()["code"]) == (409, "FOCUS_ALREADY_ACTIVE")
    assert [x["id"] for x in sql("SELECT id FROM focus_sessions WHERE user_id = %s AND status = 'active'", client.user_id)] == rival


def test_a_session_left_running_in_a_closed_tab_is_abandoned_by_the_next_start(client, sql):
    stale = sql.insert("focus_sessions", user_id=client.user_id, status="active", mode="pomodoro", duration_minutes=0,
                       started_at=utc(datetime.now(timezone.utc) - timedelta(hours=11)))
    assert client.post("/focus/start", json={"planned_minutes": 25}).status_code == 409       # 11h old still counts as live
    sql("UPDATE focus_sessions SET started_at = %s WHERE id = %s", utc(datetime.now(timezone.utc) - timedelta(hours=13)), stale)
    r = client.post("/focus/start", json={"planned_minutes": 25})
    assert r.status_code == 200
    assert sql.one("SELECT status, completed_at IS NOT NULL AS closed FROM focus_sessions WHERE id = %s", stale) == \
        {"status": "abandoned", "closed": True}


def test_a_failing_telemetry_snapshot_never_blocks_a_session(client, seed, sql, monkeypatch):
    import telemetry_engine

    def broken(*_a, **_kw):
        raise RuntimeError("profile store unavailable")
    monkeypatch.setattr(telemetry_engine, "get_profile", broken)
    tid = seed.task(client.user_id, "Essay", estimated_minutes=40)
    r = client.post("/focus/start", json={"task_id": tid, "planned_minutes": 25})
    assert r.status_code == 200
    row = sql.one("SELECT status, est_minutes FROM focus_sessions WHERE id = %s", r.get_json()["session_id"])
    assert row == {"status": "active", "est_minutes": 40}                                     # what didn't need the profile


def test_completion_survives_a_failing_fsrs_lookup_and_profile_refresh(client, seed, sql, monkeypatch):
    import fsrs_scheduler
    import telemetry_engine
    tid = seed.task(client.user_id, "Vocab cards", estimated_minutes=20)
    sid = client.post("/focus/start", json={"task_id": tid, "planned_minutes": 20}).get_json()["session_id"]

    def broken(*_a, **_kw):
        raise RuntimeError("down")
    monkeypatch.setattr(fsrs_scheduler, "get_state", broken)
    monkeypatch.setattr(telemetry_engine, "get_profile", broken)
    r = client.post("/focus/complete", json={"session_id": sid})
    assert r.status_code == 200 and r.get_json()["memory_review"] is None
    assert sql.scalar("SELECT status FROM focus_sessions WHERE id = %s", sid) == "completed"


@pytest.mark.parametrize("path", ["/focus/pause", "/focus/resume", "/focus/complete", "/focus/abandon", "/focus/checkin",
                                  "/focus/heartbeat", "/focus/extend"])
@pytest.mark.parametrize("session_id", [None, "abc", "1.5", [1], {"id": 1}])
def test_a_malformed_session_id_is_a_400_on_every_session_action(client, path, session_id):
    r = client.post(path, json={"session_id": session_id, "minutes": 5, "outcome": "done", "active_seconds": 10})
    assert r.status_code in (400, 404) and r.get_json()["code"] in ("INVALID_SESSION_ID", "SESSION_NOT_FOUND", "INVALID_INPUT")


# --------------------------------------------------------------------------- notes
def test_the_scratchpad_round_trips_and_is_private(client, make_client):
    assert client.get("/focus/notes").get_json() == {"note": ""}
    text = "Q3: re-derive the chain rule 🧠\n- check units\n" + "x" * 9_000
    assert client.post("/focus/notes", json={"note": text}).get_json() == {"success": True, "note": text}
    assert client.get("/focus/notes").get_json()["note"] == text
    assert make_client().get("/focus/notes").get_json() == {"note": ""}
    assert client.raw.post("/focus/notes", data={"note": "from a form"}, headers={"X-CSRF-Token": "test-csrf-token",
                                                                             "X-Requested-With": "XMLHttpRequest"}).status_code == 200
    assert client.get("/focus/notes").get_json()["note"] == "from a form"


@pytest.mark.parametrize("path", ["/focus/notes", "/focus/session/{sid}/note"])
def test_notes_over_10k_characters_are_refused_and_change_nothing(client, sql, path):
    sid = client.post("/focus/start", json={"planned_minutes": 25}).get_json()["session_id"]
    url = path.format(sid=sid)
    client.post(url, json={"note": "keep me"})
    r = client.post(url, json={"note": "y" * 10_001})
    assert (r.status_code, r.get_json()["code"]) == (400, "NOTE_TOO_LONG")
    assert client.get(url).get_json()["note"] == "keep me"


def test_a_session_note_is_saved_read_back_and_never_reachable_by_another_student(client, make_client, sql):
    sid = client.post("/focus/start", json={"planned_minutes": 25}).get_json()["session_id"]
    assert client.get(f"/focus/session/{sid}/note").get_json() == {"session_id": sid, "note": ""}
    assert client.post(f"/focus/session/{sid}/note", json={"note": "Stuck on Q4"}).status_code == 200
    assert client.get(f"/focus/session/{sid}/note").get_json()["note"] == "Stuck on Q4"
    other = make_client()
    for method in ("get", "post"):
        r = getattr(other, method)(f"/focus/session/{sid}/note", **({"json": {"note": "pwned"}} if method == "post" else {}))
        assert (r.status_code, r.get_json()["code"]) == (404, "SESSION_NOT_FOUND")
    assert sql.scalar("SELECT note FROM focus_sessions WHERE id = %s", sid) == "Stuck on Q4"


# --------------------------------------------------------------------------- two tabs at the same moment
def test_two_check_ins_at_once_count_as_one(client, sql, seed, meet, at_once):
    task = seed.task(client.user_id, "Essay")
    sid = client.post("/focus/start", json={"task_id": task, "planned_minutes": 25}).get_json()["session_id"]
    sql("UPDATE focus_sessions SET status = 'completed', completed_at = %s, duration_minutes = 25 WHERE id = %s", utc(NOW), sid)
    meet(focus_cockpit, "_session", patience=0.4)               # the row lock must keep the second one out
    body = {"session_id": sid, "outcome": "followup", "rating": "good"}
    answers = at_once(*[lambda: client.other_device().post("/focus/checkin", json=body) for _ in range(2)])
    assert sorted(r.status_code for r in answers) == [200, 409]
    assert sql.scalar("SELECT COUNT(*) FROM planner_tasks WHERE user_id = %s AND title LIKE 'Follow-up%%'", client.user_id) == 1
    assert sql.scalar("SELECT reps FROM fsrs_states WHERE task_id = %s", task) == 1


def test_two_resumes_at_once_count_the_pause_once(client, sql, meet, at_once):
    sid = client.post("/focus/start", json={"planned_minutes": 25}).get_json()["session_id"]
    ten_minutes_ago = (datetime.now(timezone.utc) - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    sql("UPDATE focus_sessions SET paused_at = %s WHERE id = %s", ten_minutes_ago, sid)
    meet(focus, "_parse_utc_timestamp")                         # both have seen the pause
    answers = at_once(*[lambda: client.other_device().post("/focus/resume", json={"session_id": sid}) for _ in range(2)])
    assert sorted(r.status_code for r in answers) == [200, 409]
    row = sql.one("SELECT paused_at, total_paused_seconds FROM focus_sessions WHERE id = %s", sid)
    assert row["paused_at"] is None and 600 <= row["total_paused_seconds"] < 660


def test_a_heartbeat_that_arrives_as_the_session_ends_leaves_it_alone(client, sql, monkeypatch):
    sid = client.post("/focus/start", json={"planned_minutes": 25}).get_json()["session_id"]
    before = sql.one("SELECT last_heartbeat_at, client_active_seconds FROM focus_sessions WHERE id = %s", sid)
    real = focus_cockpit._session

    def session(*args, **kw):
        row = real(*args, **kw)
        sql("UPDATE focus_sessions SET status = 'completed', completed_at = %s WHERE id = %s", utc(NOW), sid)
        return row
    monkeypatch.setattr(focus_cockpit, "_session", session)
    client.post("/focus/heartbeat", json={"session_id": sid, "active_seconds": 5})
    assert sql.one("SELECT last_heartbeat_at, client_active_seconds FROM focus_sessions WHERE id = %s", sid) == before

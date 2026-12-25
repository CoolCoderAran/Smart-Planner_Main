"""Settings (HTTP + PostgreSQL): every setting type's validation, all-or-nothing writes, stored-JSON
sanitising, per-section reset, the usage card, password-change refusals, the data tools, account
deletion (password and Google-only), and the CSV/JSON export incl. spreadsheet-formula neutralising.
(Theme persistence + the legacy 'nordic' migration live in test_dashboard; revoke + isolation in
test_security; the password-change success path and password-account deletion in test_auth_flows.)"""
import csv
import io
import json
from datetime import datetime, timedelta, timezone

import psycopg
import pytest
from werkzeug.security import generate_password_hash

import settings_store

PW = "0ld-Passw0rd-Here!"


def utc(dt):
    return dt.strftime("%Y-%m-%d %H:%M:%S")


@pytest.fixture
def user(make_client):
    return make_client("America/New_York", password_hash=generate_password_hash(PW))


def save(c, **changes):
    return c.post("/api/settings", json={"changes": changes})


# --------------------------------------------------------------------------- reading
def test_reading_settings_returns_values_and_defaults_and_every_default_is_valid(user):
    body = user.get("/api/settings").get_json()
    assert body["settings"]["timezone"] == "America/New_York" and body["settings"]["theme"] == "obsidian"
    editable = {k: v for k, v in body["defaults"].items() if k != "email"}
    r = save(user, **editable)                                                     # the defaults round-trip
    assert r.status_code == 200, r.get_json()


# --------------------------------------------------------------------------- validation, one type at a time
@pytest.mark.parametrize("key, raw, stored", [
    ("reduce_motion", True, True), ("reduce_motion", 1, True), ("reduce_motion", "ON", True), ("reduce_motion", " yes ", True),
    ("reduce_motion", "off", False), ("reduce_motion", 0, False), ("reduce_motion", "no", False),
    ("sound_volume", "60", 60), ("sound_volume", 0, 0), ("sound_volume", 100.0, 100), ("sound_volume", " 7 ", 7),
    ("theme", "  MIDNIGHT ", "midnight"), ("time_format", "24H", "24h"),
    ("default_due_time", "09:30", "09:30"), ("default_due_time", "23:59", "23:59"),
    ("timezone", "Asia/Kolkata", "Asia/Kolkata"),
    ("display_name", "  Ana \t  María  ", "Ana María"), ("display_name", "ok\x00\x07name", "okname"),
    ("ai_about", "line one\nline two", "line one\nline two"),
])
def test_valid_values_are_normalised(user, key, raw, stored):
    r = save(user, **{key: raw})
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["settings"][key] == stored
    assert user.get("/api/settings").get_json()["settings"][key] == stored            # persisted, not just echoed


@pytest.mark.parametrize("key, raw, message", [
    ("reduce_motion", "maybe", "Choose on or off."), ("reduce_motion", 2, "Choose on or off."),
    ("sound_volume", True, "Enter a whole number."), ("sound_volume", "2.5", "Enter a whole number."),
    ("sound_volume", "loud", "Enter a whole number."), ("sound_volume", None, "Enter a whole number."),
    ("sound_volume", "nan", "Enter a whole number."), ("sound_volume", "1e999", "Enter a whole number."),
    ("sound_volume", 101, "Enter a number from 0 to 100."), ("default_focus_mins", 0, "Enter a number from 1 to 240."),
    ("theme", "neon", "Pick one of the available options."), ("week_start", "", "Pick one of the available options."),
    ("default_due_time", "9:30", "Enter a time like 09:30."), ("default_due_time", "24:00", "Enter a time like 09:30."),
    ("timezone", "Mars/Olympus_Mons", "That timezone isn't recognised. Try a name like America/New_York."),
    ("timezone", "../../etc/passwd", "That timezone isn't recognised. Try a name like America/New_York."),
    ("email", "not-an-email", "Enter a valid email address."), ("email", "a@" + "b" * 250 + ".com", "Enter a valid email address."),
    ("display_name", "x" * 101, "Keep this under 100 characters."), ("default_subject", "   ", "This can't be empty."),
    ("no_such_setting", 1, "Unknown setting."),
])
def test_invalid_values_are_refused_with_a_field_message(user, key, raw, message):
    r = save(user, **{key: raw})
    assert r.status_code == 400 and r.get_json()["code"] == "VALIDATION_FAILED"
    assert r.get_json()["fields"] == {key: message}


@pytest.mark.parametrize("changes", [None, {}, [], "theme=glass", 5])
def test_a_missing_or_malformed_change_set_is_refused(user, changes):
    r = user.post("/api/settings", json={"changes": changes})
    assert r.status_code == 400 and r.get_json()["fields"] == {"_form": "No changes were provided."}


def test_one_bad_key_means_nothing_is_written(user, sql):
    r = save(user, theme="glass", display_name="New name", sound_volume=500)
    assert r.status_code == 400 and set(r.get_json()["fields"]) == {"sound_volume"}
    s = user.get("/api/settings").get_json()["settings"]
    assert s["theme"] == "obsidian" and s["display_name"] != "New name"


def test_the_study_day_must_end_after_it_starts(user):
    assert save(user, work_start="22:00").get_json()["fields"] == {"work_end": "Finish time must be after the start time."}
    assert save(user, work_start="09:00", work_end="09:00").status_code == 400
    assert save(user, work_start="06:00", work_end="23:30").status_code == 200


def readdress(c, email, password=PW, **more):
    return c.post("/api/settings", json={"changes": {"email": email, **more}, "password": password})


def test_email_changes_are_normalised_and_must_be_unique(user, make_user, sql):
    other = make_user(email="taken@syllabix.test")
    assert readdress(user, "  Taken@Syllabix.TEST ").get_json()["fields"] == {"email": "That email is already used by another account."}
    r = readdress(user, "  New.Address@Example.COM ")
    assert r.status_code == 200 and r.get_json()["settings"]["email"] == "new.address@example.com"
    assert sql.scalar("SELECT email FROM users WHERE id = %s", other) == "taken@syllabix.test"


def test_two_students_taking_one_address_at_the_same_moment_do_not_both_get_it(make_client, sql, meet, at_once):
    a, b = (make_client(password_hash=generate_password_hash(PW)) for _ in range(2))
    a.get("/api/settings"), b.get("/api/settings")
    meet(psycopg.Cursor, "execute", when=lambda _cursor, query, *_: "WHERE lower(email)" in str(query))     # both have seen that it is free
    answers = at_once(*(lambda c=c: readdress(c, "wanted@syllabix.test") for c in (a, b)))
    assert sorted(r.status_code for r in answers) == [200, 400]
    refused = next(r for r in answers if r.status_code == 400)
    assert refused.get_json()["fields"] == {"email": "That email is already used by another account."}
    assert sql.scalar("SELECT COUNT(*) FROM users WHERE email = 'wanted@syllabix.test'") == 1


def test_a_new_address_needs_the_password(user, sql):
    """Whoever has the address can have the account: that is where “Forgot password” sends the way in."""
    was = sql.scalar("SELECT email FROM users WHERE id = %s", user.user_id)
    for password, code, message in ((None, "PASSWORD_REQUIRED", "Enter your password to change your email address."), ("", "PASSWORD_REQUIRED", None),
                                    ("nope", "WRONG_PASSWORD", "That’s not your password.")):
        r = readdress(user, "mine-now@example.com", password, display_name="Somebody else")
        assert (r.status_code, r.get_json()["code"]) == (403, code) and set(r.get_json()["fields"]) == {"email_password"}
        assert message in (None, r.get_json()["error"])
    now = user.get("/api/settings").get_json()["settings"]
    assert now["email"] == was and now["display_name"] != "Somebody else"                       # nothing of it is saved
    assert save(user, email=f"  {was.upper()} ", display_name="Ana").status_code == 200          # that is no new address
    assert readdress(user, "not-an-address", None).get_json()["fields"] == {"email": "Enter a valid email address."}
    assert readdress(user, "mine-now@example.com").status_code == 200


def test_an_account_without_a_password_sets_one_before_the_address_changes(make_client, sql):
    """It was made with Google. The link for a first password goes to the old address, and that is the proof."""
    c = make_client(password_hash="x", password_set=False)
    was = sql.scalar("SELECT email FROM users WHERE id = %s", c.user_id)
    r = readdress(c, "elsewhere@example.com", "")
    assert (r.status_code, r.get_json()["code"]) == (400, "NO_PASSWORD_SET") and "Forgot password" in r.get_json()["fields"]["email"]
    assert sql.scalar("SELECT email FROM users WHERE id = %s", c.user_id) == was


WRONG = [("/api/settings", {"changes": {"email": "elsewhere@example.com"}, "password": "nope"}),
         ("/api/settings/password", {"current_password": "nope", "new_password": "N3w-Passw0rd-Here!", "confirm_password": "N3w-Passw0rd-Here!"}),
         ("/api/settings/delete-account", {"confirmation": "DELETE", "password": "nope"})]


def test_guessing_the_password_in_the_settings_is_limited_across_all_three_forms(user, sql):
    """A browser left open must not be a way to find the password out."""
    limit = settings_store.PASSWORD_FAILURES[0]
    codes = [user.post(url, json=body).status_code for url, body in (WRONG * limit)[:limit + 2]]
    assert codes == [403] * limit + [429] * 2
    r = user.post("/api/settings/delete-account", json={"confirmation": "DELETE", "password": PW})      # the right one, too late
    assert r.status_code == 429 and "Too many attempts" in r.get_json()["error"] and r.get_json()["retry_after"] > 0
    assert sql.one("SELECT 1 AS x FROM users WHERE id = %s", user.user_id)


def test_the_right_password_does_not_count_as_a_guess(user, sql):
    limit, old = settings_store.PASSWORD_FAILURES[0], PW
    for n in range(limit + 2):
        new = f"Fr3sh-Passw0rd-{n}!"
        r = user.post("/api/settings/password", json={"current_password": old, "new_password": new, "confirm_password": new})
        assert r.status_code == 200, r.get_json()
        old = new


def test_clearing_the_display_name_stores_null(user, sql):
    save(user, display_name="Someone")
    assert save(user, display_name="   ").status_code == 200
    assert sql.scalar("SELECT display_name FROM users WHERE id = %s", user.user_id) is None


def test_core_fields_and_preferences_are_saved_in_one_request(user, sql):
    assert save(user, timezone="Europe/Paris", default_focus_mins=50, theme="modern", daily_goal_mins=180).status_code == 200
    row = sql.one("SELECT timezone, default_focus_mins, preferences->>'theme' AS theme, preferences->>'daily_goal_mins' AS goal "
                  "FROM users WHERE id = %s", user.user_id)
    assert row == {"timezone": "Europe/Paris", "default_focus_mins": 50, "theme": "modern", "goal": "180"}


# --------------------------------------------------------------------------- stored JSON is never trusted
@pytest.mark.parametrize("stored", [
    '{"theme": "neon", "sound_volume": 999, "reduce_motion": "sideways", "default_due_time": "25:61", "junk": 1}',
    '[1, 2, 3]', '"just a string"', '{}',
])
def test_corrupt_stored_preferences_fall_back_to_defaults(user, sql, stored):
    sql("UPDATE users SET preferences = %s::jsonb WHERE id = %s", stored, user.user_id)
    s = user.get("/api/settings").get_json()
    for key in ("theme", "sound_volume", "reduce_motion", "default_due_time"):
        assert s["settings"][key] == s["defaults"][key], key
    assert "junk" not in s["settings"]
    assert user.get("/dashboard").status_code == 200                                    # pages render on the defaults


def test_a_valid_stored_value_survives_next_to_corrupt_ones(user, sql):
    sql("""UPDATE users SET preferences = '{"theme": "glass", "sound_volume": "loud"}'::jsonb WHERE id = %s""", user.user_id)
    s = user.get("/api/settings").get_json()["settings"]
    assert s["theme"] == "glass" and s["sound_volume"] == 60


# --------------------------------------------------------------------------- reset by section
@pytest.mark.parametrize("section", sorted(settings_store.SECTIONS))
def test_resetting_a_section_restores_only_that_sections_defaults(user, section):
    customised = {"theme": "midnight", "sound_volume": 5, "default_priority": 1, "ai_about": "I like mornings", "work_start": "06:00"}
    assert save(user, **customised).status_code == 200
    r = user.post("/api/settings/reset", json={"section": section})
    assert r.status_code == 200
    settings, defaults = r.get_json()["settings"], user.get("/api/settings").get_json()["defaults"]
    for key, value in customised.items():
        expected = defaults[key] if key in settings_store.SECTIONS[section] else value
        assert settings[key] == expected, (section, key)


@pytest.mark.parametrize("section", ["", "everything", "../ai", None])
def test_resetting_an_unknown_section_is_refused(user, section):
    r = user.post("/api/settings/reset", json={"section": section})
    assert r.status_code == 400 and r.get_json()["code"] == "INVALID_SECTION"


# --------------------------------------------------------------------------- usage card
def test_the_usage_card_counts_only_this_students_data(user, make_client, seed, sql):
    now = datetime.now(timezone.utc)
    seed.task(user.user_id, "Open")
    seed.task(user.user_id, "Done", completed=1)
    seed.task(user.user_id, "Gone", is_deleted=1)
    seed.focus_session(user.user_id, duration_minutes=40, started_at=utc(now - timedelta(hours=2)), completed_at=utc(now - timedelta(hours=1)))
    seed.event(user.user_id, "Lecture", utc(now + timedelta(days=1)), utc(now + timedelta(days=1, hours=1)))
    stranger = make_client()
    seed.task(stranger.user_id, "Not mine")
    seed.focus_session(stranger.user_id, duration_minutes=90)
    u = user.get("/api/settings/usage").get_json()
    assert (u["tasks_open"], u["tasks_completed"], u["focus_sessions"], u["focus_minutes"], u["events"]) == (1, 1, 1, 40, 1)
    assert u["ai_requests_today"] == 0 and u["ai_daily_limit"] > 0


# --------------------------------------------------------------------------- password change refusals
@pytest.mark.parametrize("body, status, code", [
    ({"current_password": "wrong", "new_password": "N3w-Passw0rd-Here!", "confirm_password": "N3w-Passw0rd-Here!"}, 403, "WRONG_PASSWORD"),
    ({"current_password": PW, "new_password": "N3w-Passw0rd-Here!", "confirm_password": "N3w-Passw0rd-Typo!"}, 400, "PASSWORD_MISMATCH"),
    ({"current_password": PW, "new_password": "short1!A", "confirm_password": "short1!A"}, 400, "WEAK_PASSWORD"),
    ({"current_password": PW, "new_password": "alllowercase-123!", "confirm_password": "alllowercase-123!"}, 400, "WEAK_PASSWORD"),
    ({"current_password": PW, "new_password": "NoDigitsHere-Ever!", "confirm_password": "NoDigitsHere-Ever!"}, 400, "WEAK_PASSWORD"),
    ({"current_password": PW, "new_password": "NoSymbols12345abc", "confirm_password": "NoSymbols12345abc"}, 400, "WEAK_PASSWORD"),
    ({"current_password": PW, "new_password": PW, "confirm_password": PW}, 400, "PASSWORD_REUSED"),
    ({}, 403, "WRONG_PASSWORD"),
])
def test_password_changes_are_refused_for_the_right_reason_and_change_nothing(user, sql, body, status, code):
    before = sql.one("SELECT password_hash, session_version FROM users WHERE id = %s", user.user_id)
    r = user.post("/api/settings/password", json=body)
    assert (r.status_code, r.get_json()["code"]) == (status, code)
    assert sql.one("SELECT password_hash, session_version FROM users WHERE id = %s", user.user_id) == before


def test_a_google_only_account_is_told_to_set_a_password_first(make_client):
    c = make_client(password_set=False, google_sub="g-123")
    r = c.post("/api/settings/password", json={"current_password": "", "new_password": "N3w-Passw0rd-Here!",
                                               "confirm_password": "N3w-Passw0rd-Here!"})
    assert (r.status_code, r.get_json()["code"]) == (400, "NO_PASSWORD_SET")


# --------------------------------------------------------------------------- data tools
@pytest.fixture
def history(user, make_client, seed, sql):
    stranger = make_client()
    user.get("/api/achievements")                         # (writes down which badges there are)
    ach = "mastery_night_owl"
    for uid in (user.user_id, stranger.user_id):
        seed.task(uid, "Open")
        seed.task(uid, "Done", completed=1)
        seed.task(uid, "Trashed", is_deleted=1)
        seed.focus_session(uid, duration_minutes=30)
        seed.focus_session(uid, status="active", completed_at=None, duration_minutes=0)
        sql("INSERT INTO user_achievements (user_id, achievement_id) VALUES (%s, %s)", uid, ach)
        for archived in (False, True):
            thread = sql.insert("chat_threads", user_id=uid, title="Exams", is_archived=archived)
            sql.insert("chat_messages", thread_id=thread, user_id=uid, role="user", content="When is my exam?")
    return stranger


@pytest.mark.parametrize("target, table, kept_where, removed", [
    ("completed-tasks", "planner_tasks", "TRUE", 2),
    ("focus-history", "focus_sessions", "status = 'active'", 1),
    ("achievements", "user_achievements", "FALSE", 1),
    ("chat-history", "chat_threads", "FALSE", 2),
    ("chat-history", "chat_messages", "FALSE", 2),
])
def test_each_data_tool_clears_exactly_its_data_for_this_student(user, history, sql, target, table, kept_where, removed):
    count = f"SELECT COUNT(*) FROM {table} WHERE user_id = %s"
    theirs = sql.scalar(count, history.user_id)
    r = user.post(f"/api/settings/data/{target}", json={"confirm": True})
    assert r.status_code == 200 and r.get_json()["removed"] == removed
    if target == "completed-tasks":
        assert [t["title"] for t in sql("SELECT title FROM planner_tasks WHERE user_id = %s", user.user_id)] == ["Open"]
    else:
        assert sql.scalar(count, user.user_id) == sql.scalar(f"{count} AND {kept_where}", user.user_id)
    assert sql.scalar(count, history.user_id) == theirs                                    # nobody else's data moves


def test_reset_badges_stay_away_and_can_be_earned_again(make_client, seed, sql):
    """They are worked out from what the student has done, so all of them used to be back as soon as Analytics was opened."""
    c, now = make_client("America/New_York"), datetime.now(timezone.utc)
    task = seed.task(c.user_id, "Vocabulary")

    def session(ago):
        seed.focus_session(c.user_id, duration_minutes=70, started_at=utc(now - ago - timedelta(minutes=70)), completed_at=utc(now - ago))
    for days in (1, 2, 3):
        session(timedelta(days=days))
    c.post("/api/rules", json={"lisp_code": "(defrule mine :soft (task) 1)"})
    sql("INSERT INTO fsrs_states (user_id, task_id, reps) VALUES (%s, %s, 12)", c.user_id, task)
    sql("INSERT INTO rescue_proposals (user_id, payload, consumed_at) VALUES (%s, '{}', now() - interval '5 hours')", c.user_id)
    sql("UPDATE symbolic_rules SET created_at = created_at - interval '5 hours' WHERE user_id = %s", c.user_id)
    badges = lambda: {b["id"].removeprefix("mastery_") for b in c.get("/api/achievements").get_json()["badges"] if b["unlocked"]}      # noqa: E731
    had = badges()
    assert {"first_flame", "deep_diver", "flow_master", "rule_architect", "rescue_pilot", "memory_keeper"} <= had
    assert c.get("/api/settings/usage").get_json()["achievements"] == len(had)                  # the same number as on Analytics
    assert c.post("/api/settings/data/achievements", json={"confirm": True}).get_json()["removed"] == len(had)
    assert badges() == set() and c.get("/api/settings/usage").get_json()["achievements"] == 0
    c.post("/planner/add", json={"title": "Essay"})                                             # (looks for badges as well)
    assert badges() == set()
    sql("UPDATE users SET badges_since = badges_since - interval '3 hours' WHERE id = %s", c.user_id)
    session(timedelta(hours=1))
    sql("UPDATE fsrs_states SET reps = 22 WHERE task_id = %s", task)
    assert badges() == {"deep_diver", "flow_master", "memory_keeper"}                            # but not three days in a row


@pytest.mark.parametrize("body", [{}, {"confirm": "true"}, {"confirm": 1}, {"confirm": False}])
def test_data_tools_need_an_explicit_boolean_confirmation(user, history, sql, body):
    r = user.post("/api/settings/data/focus-history", json=body)
    assert (r.status_code, r.get_json()["code"]) == (400, "CONFIRM_REQUIRED")
    assert sql.scalar("SELECT COUNT(*) FROM focus_sessions WHERE user_id = %s", user.user_id) == 2


@pytest.mark.parametrize("target", ["everything", "users", "planner_tasks;DROP", "COMPLETED-TASKS"])
def test_unknown_data_tools_are_404(user, target):
    r = user.post(f"/api/settings/data/{target}", json={"confirm": True})
    assert (r.status_code, r.get_json()["code"]) == (404, "INVALID_TARGET")


# --------------------------------------------------------------------------- account deletion
@pytest.mark.parametrize("confirmation", ["", "delete", "DELETE ME", None])
def test_deleting_needs_the_typed_confirmation(user, sql, confirmation):
    r = user.post("/api/settings/delete-account", json={"confirmation": confirmation, "password": PW})
    assert (r.status_code, r.get_json()["code"]) == (400, "CONFIRM_REQUIRED")
    assert sql.scalar("SELECT COUNT(*) FROM users WHERE id = %s", user.user_id) == 1


def test_a_google_only_account_deletes_with_the_typed_confirmation_and_everything_cascades(make_client, seed, sql, resend_fake):
    c = make_client(password_set=False, google_sub="g-456")
    email = sql.scalar("SELECT email FROM users WHERE id = %s", c.user_id)
    sql("INSERT INTO newsletter_subscribers (email) VALUES (%s)", email)
    tid = seed.task(c.user_id, "Essay")
    seed.focus_session(c.user_id, task_id=tid, duration_minutes=30)
    seed.event(c.user_id, "Lecture", "2030-01-01 10:00:00", "2030-01-01 11:00:00")
    r = c.post("/api/settings/delete-account", json={"confirmation": " DELETE "})
    assert r.status_code == 200 and r.get_json()["redirect"] == "/"
    for table in ("users", "planner_tasks", "focus_sessions", "events"):
        key = "id" if table == "users" else "user_id"
        assert sql.scalar(f"SELECT COUNT(*) FROM {table} WHERE {key} = %s", c.user_id) == 0, table
    assert sql.scalar("SELECT COUNT(*) FROM newsletter_subscribers WHERE lower(email) = %s", email) == 0
    assert c.get("/api/settings").status_code == 401                                       # the session is gone too


# --------------------------------------------------------------------------- export
@pytest.fixture
def exportable(user, seed, sql):
    seed.task(user.user_id, "=HYPERLINK(\"http://evil\")", notes="+cmd|' /C calc'!A0")
    seed.task(user.user_id, "@SUM(1+1)", subject="-2+3")
    seed.task(user.user_id, "Trashed", is_deleted=1)
    seed.task(user.user_id, "Révision 🧪, with \"quotes\"")
    seed.event(user.user_id, "Lecture", "2030-01-01 10:00:00", "2030-01-01 11:00:00", location="\tTab-led")
    return user


def test_the_csv_export_neutralises_spreadsheet_formulas(exportable):
    r = exportable.raw.get("/settings/export")
    assert r.status_code == 200 and "attachment; filename=syllabix-export-" in r.headers["Content-Disposition"]
    cells = [cell for row in csv.reader(io.StringIO(r.get_data(as_text=True))) for cell in row]
    assert "'=HYPERLINK(\"http://evil\")" in cells and "'+cmd|' /C calc'!A0" in cells and "'@SUM(1+1)" in cells
    assert "'-2+3" in cells and "'\tTab-led" in cells and "Révision 🧪, with \"quotes\"" in cells
    assert not any(c[:1] in ("=", "+", "-", "@", "\t", "\r") for c in cells)
    assert "Trashed" not in cells


def test_the_json_export_is_complete_and_raw(exportable):
    r = exportable.raw.get("/settings/export?format=JSON")
    assert r.status_code == 200 and r.mimetype == "application/json"
    data = json.loads(r.get_data(as_text=True))
    assert {"exported_at", "note", "profile", "settings", "tasks", "focus_sessions", "events", "achievements", "rules", "chats", "reviews", "notepad"} <= set(data)
    titles = [t["title"] for t in data["tasks"]]
    assert "=HYPERLINK(\"http://evil\")" in titles and "Trashed" not in titles                # JSON keeps values verbatim
    assert data["profile"]["timezone"] == "America/New_York" and "password_hash" not in json.dumps(data)


def test_the_export_has_everything_a_student_has_written(user, make_client, seed, sql):
    """Chats, rules, the notepad and the notes of a session used to be missing, although it says “everything you’ve created”."""
    stranger = make_client()
    for uid, whose in ((user.user_id, "my"), (stranger.user_id, "THEIR")):
        first, second = seed.task(uid, f"{whose} reading"), seed.task(uid, f"{whose} essay", recurrence="weekly:mon")
        sql("INSERT INTO task_dependencies (user_id, task_id, depends_on_task_id) VALUES (%s, %s, %s)", uid, second, first)
        seed.focus_session(uid, task_id=second, duration_minutes=40, note=f"{whose} session note", outcome="progress")
        sql("UPDATE users SET focus_notes = %s WHERE id = %s", f"{whose} notepad", uid)
        sql.insert("symbolic_rules", user_id=uid, name="calm", kind="soft", source_nl=f"{whose} wish", lisp_code=f'(defrule calm :soft "{whose} rule" (task) 1)')
        sql("INSERT INTO fsrs_states (user_id, task_id, reps) VALUES (%s, %s, 3)", uid, first)
        thread = sql.insert("chat_threads", user_id=uid, title=f"{whose} chat")
        for role, text in (("user", f"{whose} question"), ("assistant", f"{whose} answer")):
            sql("INSERT INTO chat_messages (thread_id, user_id, role, content) VALUES (%s, %s, %s, %s)", thread, uid, role, text)
    text = user.raw.get("/settings/export?format=json").get_data(as_text=True)
    data = json.loads(text)
    assert data["notepad"] == "my notepad" and [(m["title"], m["said_by"], m["text"]) for m in data["chats"]] == [
        ("my chat", "user", "my question"), ("my chat", "assistant", "my answer")]
    assert [(r["written_as"], r["code"]) for r in data["rules"]] == [("my wish", '(defrule calm :soft "my rule" (task) 1)')]
    assert [(t["title"], t["recurrence"], len(t["waits_for"])) for t in data["tasks"]] == [("my reading", None, 0), ("my essay", "weekly:mon", 1)]
    assert data["tasks"][1]["waits_for"] == [data["tasks"][0]["id"]] and data["reviews"][0]["reviews_done"] == 3
    assert data["focus_sessions"][0]["note"] == "my session note" and data["focus_sessions"][0]["outcome"] == "progress"
    table = user.raw.get("/settings/export").get_data(as_text=True)
    cells = [cell for row in csv.reader(io.StringIO(table)) for cell in row]
    for wanted in ("my notepad", "my question", "my answer", "my wish", "my session note", "weekly:mon", "NOTEPAD", "SCHEDULING RULES", "SYLLABIX AI CHATS (UTC)"):
        assert wanted in cells, wanted
    assert str(data["tasks"][0]["id"]) in cells and "THEIR" not in table + text

"""Planner over HTTP + PostgreSQL: the 3-pane page and view model, task/subtask CRUD and
validation, batch actions, quick-add (fields, recurrence, prerequisites), deterministic and AI
parsing (graceful without a key), drag-and-drop reorder, recurrence on completion, the inspector
(edges, est vs actual, placement reasons, rule traces) and rule insights."""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

import planner
import planner_view
from support.clock import noon_zone
from support.fakes import completion
from support.samples import RULES

HERE = noon_zone()                             # where these students live: midnight is 12 hours away
TODAY = datetime.now(ZoneInfo(HERE)).date()


def d(n):
    return (TODAY + timedelta(days=n)).isoformat()


def add(c, **kw):
    r = c.post("/planner/quick-add", json=kw)
    return r, (r.get_json() or {}).get("task", {})


@pytest.fixture
def client(make_client):
    return make_client(HERE)


@pytest.fixture
def prereq(client):
    """The client plus a "Data cleaning" task other tests use as a prerequisite."""
    _r, task = add(client, title="Data cleaning", subject="Stats", priority=1, due_date=d(1), due_time="17:00",
                   estimated_minutes=90)
    client.prereq = task
    return client


# --------------------------------------------------------------------------- page + view model
def test_the_page_renders_the_3_pane_workspace(client):
    html = client.raw.get("/planner").get_data(as_text=True)
    for marker in ('id="planner-data"', 'id="inspector"', 'id="plInput"', 'data-view="blocked"', 'id="batchBar"',
                   'role="tablist"', 'id="plSort"', 'id="plFilterMenu"', 'data-inspector-default="closed"'):
        assert marker in html, marker
    assert all(f'data-mod="{m}"' in html for m in ("pulse", "courses", "rules"))
    assert html.index('id="plBar"') < html.index('role="tablist"') < html.index('id="plRescue"')
    assert ">New task<" not in html


def test_the_legacy_json_route_and_the_view_model(client):
    assert set(client.get("/planner").get_json()) == {"tasks"}
    view = client.get("/planner/view").get_json()
    assert len(view["days"]) == 7 and view["days"][0]["date"] == TODAY.isoformat()
    assert view["days"][0]["capacity_minutes"] == view["max_daily_minutes"] and view["ai_configured"] is False
    assert view["sustainable_source"] in ("learned", "default") and 0 < view["sustainable_daily_minutes"] <= 24 * 60


# --------------------------------------------------------------------------- CRUD + validation
def test_add_update_toggle_and_delete_a_task(client, sql):
    task = client.post("/planner/add", json={"title": "Essay", "subject": "English", "estimated_minutes": 60,
                                             "priority": 2, "due_date": d(2)}).get_json()["task"]
    r = client.post(f"/planner/update/{task['id']}", json={"title": "Essay v2", "estimated_minutes": 75, "priority": 1,
                                                           "due_date": d(3), "subject": "Lit", "notes": "outline first"})
    row = sql.one("SELECT title, estimated_minutes, priority, due_date, subject, notes FROM planner_tasks WHERE id = %s",
                  task["id"])
    assert r.status_code == 200 and row == {"title": "Essay v2", "estimated_minutes": 75, "priority": 1, "due_date": d(3),
                                            "subject": "Lit", "notes": "outline first"}
    assert client.post(f"/planner/toggle/{task['id']}").status_code == 200
    assert sql.one("SELECT completed, completed_at FROM planner_tasks WHERE id = %s", task["id"])["completed"] == 1
    client.post(f"/planner/toggle/{task['id']}")
    assert sql.one("SELECT completed, completed_at FROM planner_tasks WHERE id = %s", task["id"]) == {"completed": 0,
                                                                                                     "completed_at": None}
    assert client.post(f"/planner/delete/{task['id']}").status_code == 200
    assert sql.scalar("SELECT is_deleted FROM planner_tasks WHERE id = %s", task["id"]) == 1
    assert client.post(f"/planner/delete/{task['id']}").status_code == 404           # already gone
    assert client.post(f"/planner/update/{task['id']}", json={"title": "zombie"}).status_code == 404


def test_deleting_a_parent_deletes_its_subtasks(client, sql):
    parent = client.post("/planner/add", json={"title": "Project"}).get_json()["task"]["id"]
    sub = client.post("/planner/subtask/add", json={"parent_id": parent, "title": "Step 1"}).get_json()["task"]["id"]
    client.delete(f"/planner/delete/{parent}")
    assert sql.scalar("SELECT is_deleted FROM planner_tasks WHERE id = %s", sub) == 1


@pytest.mark.parametrize("body, code", [
    ({"title": "   "}, "VALIDATION_ERROR"), ({"title": "x" * 256}, "VALIDATION_ERROR"),
    ({"title": "x", "estimated_minutes": 0}, "VALIDATION_ERROR"), ({"title": "x", "estimated_minutes": 1441}, "VALIDATION_ERROR"),
    ({"title": "x", "estimated_minutes": "abc"}, "VALIDATION_ERROR"), ({"title": "x", "due_date": "2027-13-40"}, "VALIDATION_ERROR"),
    ({"title": "x", "due_date": "9999-12-31"}, "VALIDATION_ERROR"), ({"title": "x", "due_date": "0001-01-01"}, "VALIDATION_ERROR"),
    ({"title": "x", "due_date": "2027-02-30"}, "VALIDATION_ERROR"), ({"title": "x", "due_time": "25:61", "due_date": "2030-01-01"}, "VALIDATION_ERROR"),
    ({"title": "p1"}, "VALIDATION_ERROR"),                                              # only a shortcut, no title left
])
def test_invalid_task_input_is_rejected_with_nothing_written(client, sql, body, code):
    r = client.post("/planner/add", json=body)
    assert r.status_code == 400 and r.get_json()["code"] == code
    assert sql.scalar("SELECT COUNT(*) FROM planner_tasks WHERE user_id = %s", client.user_id) == 0


def test_titles_at_the_limit_unicode_and_long_notes_round_trip(client, sql):
    title = "Révision 🧪 — " + "é" * 242
    assert len(title) == 255
    task = client.post("/planner/add", json={"title": title, "notes": "n" * 9000}).get_json()["task"]
    row = sql.one("SELECT title, notes FROM planner_tasks WHERE id = %s", task["id"])
    assert row["title"] == title and len(row["notes"]) == 5000                          # notes are capped, not rejected
    listed = client.get("/planner/view").get_json()["tasks"]
    assert any(t["title"] == title for t in listed)


@pytest.mark.parametrize("typed, title, days", [
    ("Read chapter 4 today p1", "Read chapter 4", 0), ("Tomorrow: pack the lab kit", ": pack the lab kit", 1),
    ("Summarise today's lecture", "Summarise today's lecture", None), ("Tomorrow’s homework", "Tomorrow’s homework", None),
    ("Finish today's worksheet tomorrow", "Finish today's worksheet", 1), ("Print today, hand in tomorrow", "Print , hand in tomorrow", 0),
])
def test_a_day_in_the_title_becomes_the_due_date_unless_it_belongs_to_the_next_word(client, typed, title, days):
    client.post("/api/settings", json={"changes": {"default_due_time": "17:00"}})
    task = client.post("/planner/add", json={"title": typed}).get_json()["task"]
    assert (task["title"], task["due_date"]) == (title, None if days is None else d(days))
    assert task["due_time"] == (None if days is None else "23:59")                          # the whole day, not until five
    step = client.post("/planner/subtask/add", json={"parent_id": task["id"], "title": typed}).get_json()["task"]
    assert (step["title"], step["due_date"]) == (task["title"], task["due_date"])


def test_a_leap_day_due_date_is_accepted(client, sql):
    task = client.post("/planner/add", json={"title": "Leap essay", "due_date": "2028-02-29"}).get_json()["task"]
    assert sql.scalar("SELECT due_date FROM planner_tasks WHERE id = %s", task["id"]) == "2028-02-29"


def test_a_subtask_needs_a_title_that_fits(client, sql):
    parent = add(client, title="Essay")[1]["id"]
    for title, code in (("today p1", "TITLE_REQUIRED"), ("x" * 256, "TITLE_TOO_LONG")):
        r = client.post("/planner/subtask/add", json={"parent_id": parent, "title": title})
        assert (r.status_code, r.get_json()["code"]) == (400, code)
    assert sql.scalar("SELECT COUNT(*) FROM planner_tasks WHERE parent_id = %s", parent) == 0


@pytest.mark.parametrize("body, status, code", [
    ({"parent_id": "abc", "title": "x"}, 400, "INVALID_PARENT_ID"), ({"parent_id": 0, "title": ""}, 400, None),
    ({"parent_id": 999999999, "title": "x"}, 404, "PARENT_TASK_NOT_FOUND"),
])
def test_subtask_validation(client, body, status, code):
    r = client.post("/planner/subtask/add", json=body)
    assert r.status_code == status and (code is None or r.get_json()["code"] == code)


def test_batch_complete_delete_and_shift_today(client, sql):
    ids = [client.post("/planner/add", json={"title": f"T{i}", "due_date": d(5)}).get_json()["task"]["id"] for i in range(3)]
    r = client.post("/planner/batch", json={"action": "shift_today", "task_ids": ids[:2]})
    assert r.status_code == 200 and r.get_json()["updated"] == 2
    assert {x["due_date"] for x in sql("SELECT due_date FROM planner_tasks WHERE id = ANY(%s)", ids[:2])} == {TODAY.isoformat()}
    client.post("/planner/batch", json={"action": "complete", "task_ids": [ids[0], ids[0]]})        # duplicates collapse
    assert sql.scalar("SELECT completed FROM planner_tasks WHERE id = %s", ids[0]) == 1
    client.post("/planner/batch", json={"action": "delete", "task_ids": ids[1:]})
    assert sql.scalar("SELECT COUNT(*) FROM planner_tasks WHERE id = ANY(%s) AND is_deleted = 1", ids[1:]) == 2


@pytest.mark.parametrize("body, code", [
    ({"action": "explode", "task_ids": [1]}, "INVALID_BATCH_ACTION"), ({"action": "complete", "task_ids": []}, "TASK_IDS_REQUIRED"),
    ({"action": "complete", "task_ids": "1,2"}, "TASK_IDS_REQUIRED"), ({"action": "complete", "task_ids": ["x"]}, "INVALID_TASK_IDS"),
    ({"action": "complete", "task_ids": list(range(1, 102))}, "BATCH_TOO_LARGE"),
])
def test_batch_validation(client, body, code):
    r = client.post("/planner/batch", json=body)
    assert r.status_code == 400 and r.get_json()["code"] == code


def test_a_batch_touching_someone_elses_task_changes_nothing(make_client, sql):
    alice, bob = make_client(), make_client()
    mine = alice.post("/planner/add", json={"title": "Mine"}).get_json()["task"]["id"]
    theirs = bob.post("/planner/add", json={"title": "Theirs"}).get_json()["task"]["id"]
    r = alice.post("/planner/batch", json={"action": "delete", "task_ids": [mine, theirs]})
    assert r.status_code == 404
    assert sql.scalar("SELECT COUNT(*) FROM planner_tasks WHERE id = ANY(%s) AND is_deleted = 1", [mine, theirs]) == 0


# --------------------------------------------------------------------------- quick-add
def test_quick_add_saves_structured_fields(prereq):
    a = prereq.prereq
    assert (a["priority"], a["due_date"], a["due_time"], a["estimated_minutes"], a["subject"]) == (1, d(1), "17:00", 90, "Stats")


def test_quick_add_with_recurrence_and_a_prerequisite(prereq, sql):
    r, b = add(prereq, title="Write about today's results p1", depends_on=[prereq.prereq["id"]], recurrence="weekly:mon,wed",
               estimated_minutes=45)
    assert b["title"] == "Write about today's results p1" and b["priority"] == 2      # not re-parsed by the legacy parser
    assert b["recurrence"] == "weekly:mon,wed" and b["due_date"] >= TODAY.isoformat()
    assert datetime.fromisoformat(b["due_date"]).weekday() in (0, 2)
    assert sql.scalar("SELECT COUNT(*) FROM task_dependencies WHERE task_id = %s AND depends_on_task_id = %s",
                      b["id"], prereq.prereq["id"]) == 1


def test_quick_add_rejections(prereq, make_client):
    _, foreign = add(make_client(), title="Someone else's task")
    assert add(prereq, title="x", depends_on=[foreign["id"]])[0].status_code == 404
    assert add(prereq, title="x", recurrence="every tuesday")[0].status_code == 400
    assert add(prereq, title="x", depends_on=list(range(1, 20)))[0].status_code == 400
    assert add(prereq, title="   ")[0].status_code == 400
    assert add(prereq, title="x", due_date="2027-13-40")[0].status_code == 400


def test_a_double_submitted_quick_add_creates_two_distinct_tasks(client, sql):
    """No hidden de-duplication: two identical submissions are two tasks (the UI disables the
    button while saving); both are real, independently editable rows."""
    r1, t1 = add(client, title="Flashcards", estimated_minutes=20)
    r2, t2 = add(client, title="Flashcards", estimated_minutes=20)
    assert r1.status_code == r2.status_code == 201 and t1["id"] != t2["id"]
    assert sql.scalar("SELECT COUNT(*) FROM planner_tasks WHERE user_id = %s AND title = 'Flashcards'", client.user_id) == 2


# --------------------------------------------------------------------------- parsing
def test_server_parse_matches_planner_nlp_and_resolves_prerequisites(prereq):
    p = prereq.post("/planner/parse", json={"text": 'Lab report fri 5pm p1 #stats 45m after "Data cleaning"'}).get_json()["parsed"]
    assert p["title"] == "Lab report" and p["priority"] == 1 and p["estimated_minutes"] == 45 and p["subject"] == "Stats"
    assert p["depends_on"] == [{"title": "Data cleaning", "id": prereq.prereq["id"]}]


def test_ai_parse_without_a_key_is_503_with_the_local_parse(client):
    r = client.post("/planner/parse/ai", json={"text": "add a two hour p1 physics lab draft due next thursday"})
    body = r.get_json()
    assert r.status_code == 503 and body["code"] == "AI_NOT_CONFIGURED"
    assert body["parsed"]["title"] == "physics lab draft" and body["parsed"]["priority"] == 1


def test_ai_parse_uses_structured_outputs_and_the_deterministic_date(prereq, use_ai):
    wrong_date = (TODAY + timedelta(days=40)).isoformat()
    fake = use_ai(completion(parsed=planner_view.ParsedTask(
        title="Physics lab draft", subject="physics", due_expression="tomorrow", due_date=wrong_date, due_time=None,
        estimated_minutes=120, priority=1, recurrence=None, depends_on_titles=["data cleaning"], notes=None), usage=(10, 5)))
    r = prereq.post("/planner/parse/ai", json={"text": "Add a two-hour P1 physics lab draft due tomorrow after I finish data cleaning"})
    body = r.get_json()
    assert r.status_code == 200 and body["source"] == "ai" and fake.calls[0]["response_format"] is planner_view.ParsedTask
    assert body["parsed"]["due_date"] == d(1)                                         # the resolver beats the model's arithmetic
    assert body["parsed"]["estimated_minutes"] == 120 and body["parsed"]["priority"] == 1 and body["parsed"]["subject"] == "Physics"
    assert body["parsed"]["depends_on"] == [{"title": "data cleaning", "id": prereq.prereq["id"]}]
    system = fake.calls[0]["messages"][0]["content"]
    assert TODAY.isoformat() in system and "Data cleaning" in system


@pytest.mark.parametrize("reply, wanted, warnings", [
    ({"due_expression": "tomorrow at 5pm", "due_time": "08:00"}, {"due_date": d(1), "due_time": "17:00"}, 0),             # the words count
    ({"due_expression": "before the break", "due_date": d(9), "due_time": "08:00"}, {"due_date": d(9), "due_time": "08:00"}, 0),
    ({"due_date": "2027-02-30", "due_time": "25:00"}, {"due_date": None, "due_time": None}, 1),
    ({"recurrence": "weekly:tue,thu", "notes": "  Bring goggles.  "}, {"recurrence": "weekly:tue,thu", "notes": "Bring goggles."}, 0),
    ({"recurrence": "every other week", "priority": 9, "estimated_minutes": 100_000}, {"recurrence": None, "priority": None, "estimated_minutes": None}, 0),
])
def test_what_the_model_says_is_checked_before_it_is_shown(client, use_ai, reply, wanted, warnings):
    fields = dict.fromkeys(("subject", "due_expression", "due_date", "due_time", "estimated_minutes", "priority", "recurrence", "notes"))
    use_ai(completion(parsed=planner_view.ParsedTask(**{**fields, "title": " Lab \n report ", "depends_on_titles": [], **reply}), usage=(10, 5)))
    parsed = client.post("/planner/parse/ai", json={"text": "lab report"}).get_json()["parsed"]
    assert parsed["title"] == "Lab report" and {k: parsed[k] for k in wanted} == wanted and len(parsed["warnings"]) == warnings


def test_a_dictated_novel_is_not_sent_to_the_model(client, use_ai):
    fake = use_ai()
    for text, code in (("  \n ", "TEXT_REQUIRED"), ("word " * 200, "TEXT_TOO_LONG")):
        r = client.post("/planner/parse/ai", json={"text": text})
        assert (r.status_code, r.get_json()["code"]) == (400, code)
    assert fake.calls == []


def test_an_ai_parse_refusal_falls_back_to_the_local_parse(client, use_ai):
    use_ai(completion(refusal="I can't help with that."))
    r = client.post("/planner/parse/ai", json={"text": "something odd"})
    assert r.status_code == 422 and r.get_json()["parsed"]["title"] == "something odd"


# --------------------------------------------------------------------------- drag and drop + recurrence
def test_reorder_saves_order_priority_and_dropped_day(client, sql, make_client):
    _, t1 = add(client, title="One", priority=2)
    _, t2 = add(client, title="Two", priority=2)
    r = client.post("/planner/reorder", json={"ordered_ids": [t2["id"], t1["id"]], "moved_id": t2["id"], "priority": 1})
    rows = {x["id"]: x for x in sql("SELECT id, sort_order, priority FROM planner_tasks WHERE id = ANY(%s)", [t1["id"], t2["id"]])}
    assert r.status_code == 200 and rows[t2["id"]]["sort_order"] < rows[t1["id"]]["sort_order"]
    assert rows[t2["id"]]["priority"] == 1 and rows[t1["id"]]["priority"] == 2
    client.post("/planner/reorder", json={"ordered_ids": [t1["id"]], "moved_id": t1["id"], "due_date": d(3)})
    assert sql.one("SELECT due_date, due_time FROM planner_tasks WHERE id = %s", t1["id"]) == {"due_date": d(3), "due_time": "23:59"}
    _, foreign = add(make_client(), title="Not yours")
    assert client.post("/planner/reorder", json={"ordered_ids": [foreign["id"]]}).status_code == 404
    assert client.post("/planner/reorder", json={"ordered_ids": [t1["id"]], "moved_id": t1["id"], "priority": 7}).status_code == 400


def test_a_drop_that_is_refused_moves_nothing(client, sql, make_client):
    one, two = (add(client, title=t, due_date=d(1), priority=2)[1]["id"] for t in ("One", "Two"))
    client.post("/planner/reorder", json={"ordered_ids": [one, two]})
    foreign = add(make_client(), title="Not yours")[1]["id"]
    before = sql("SELECT sort_order, priority, due_date FROM planner_tasks WHERE user_id = %s ORDER BY id", client.user_id)
    for change, status in (({"moved_id": "one"}, 400), ({"moved_id": foreign, "priority": 1}, 404), ({"moved_id": two, "due_date": "soon"}, 400)):
        r = client.post("/planner/reorder", json={"ordered_ids": [two, one], **change})
        assert r.status_code == status, change
    assert sql("SELECT sort_order, priority, due_date FROM planner_tasks WHERE user_id = %s ORDER BY id", client.user_id) == before
    client.post("/planner/reorder", json={"ordered_ids": [two, one], "moved_id": two, "due_date": ""})                   # dropped on "No date"
    assert sql.scalar("SELECT due_date FROM planner_tasks WHERE id = %s", two) is None


def test_completing_a_recurring_task_adds_the_next_occurrence_once(client, sql):
    _, b = add(client, title="Weekly review", recurrence="weekly:mon,wed", estimated_minutes=45)
    client.post(f"/planner/toggle/{b['id']}")
    spawned = sql("SELECT due_date, completed FROM planner_tasks WHERE user_id = %s AND title = %s ORDER BY id",
                  client.user_id, b["title"])
    assert len(spawned) == 2 and spawned[1]["completed"] == 0 and spawned[1]["due_date"] > b["due_date"]
    assert datetime.fromisoformat(spawned[1]["due_date"]).weekday() in (0, 2)
    client.post(f"/planner/toggle/{b['id']}")
    client.post(f"/planner/toggle/{b['id']}")
    assert sql.scalar("SELECT COUNT(*) FROM planner_tasks WHERE user_id = %s AND title = %s AND completed = 0",
                      client.user_id, b["title"]) == 1


def test_a_repeating_task_whose_date_cannot_be_read_repeats_from_today(client, sql):
    """Older rows can hold what the date check refuses today, such as a year typed only halfway."""
    for stored in ("0202-12-23", "soon", None):
        _, b = add(client, title=f"Review {stored}", recurrence="daily")
        sql("UPDATE planner_tasks SET due_date = %s WHERE id = %s", stored, b["id"])
        assert client.post(f"/planner/toggle/{b['id']}").status_code == 200, stored
        assert sql.scalar("SELECT due_date FROM planner_tasks WHERE user_id = %s AND title = %s AND completed = 0",
                          client.user_id, b["title"]) == d(1), stored


def test_recurrence_can_be_set_and_cleared_only_by_the_owner(client, sql, make_client):
    _, t = add(client, title="Gym")
    r = client.post(f"/planner/recurrence/{t['id']}", json={"recurrence": "daily"})
    assert r.status_code == 200
    assert client.post(f"/planner/recurrence/{t['id']}", json={"recurrence": None}).status_code == 200
    assert sql.scalar("SELECT recurrence FROM planner_tasks WHERE id = %s", t["id"]) is None
    assert make_client().post(f"/planner/recurrence/{t['id']}", json={"recurrence": "daily"}).status_code == 404


# --------------------------------------------------------------------------- inspector + rule insights
@pytest.fixture
def inspected(make_client, sql):
    c = make_client(HERE)
    _, pre = add(c, title="Clean the dataset", subject="Stats", priority=1, due_date=d(1), estimated_minutes=60)
    _, main = add(c, title="Calc problem set", subject="Math", priority=2, due_date=d(2), estimated_minutes=100,
                  depends_on=[pre["id"]])
    sub = c.post("/planner/subtask/add", json={"parent_id": main["id"], "title": "Problems 1-5"}).get_json()["task"]
    start = datetime.combine(TODAY + timedelta(days=1), datetime.min.time().replace(hour=14), ZoneInfo(HERE)).astimezone(timezone.utc)
    sql.insert("events", user_id=c.user_id, title="Study", start_time=start.strftime("%Y-%m-%d %H:%M:%S"),
               end_time=(start + timedelta(minutes=50)).strftime("%Y-%m-%d %H:%M:%S"), source="ai", planner_task_id=sub["id"])
    sql("INSERT INTO focus_sessions (user_id, task_id, duration_minutes, status, started_at) VALUES (%s, %s, 35, 'completed', now())",
        c.user_id, sub["id"])
    c.post("/api/rules", json={"lisp_code": RULES["no_late_math"]})
    c.post("/api/rules", json={"lisp_code": '(defrule early-math :soft (task slot) (if (and (string-equal (task-course task) "Math") '
                                            '(< (slot-hour slot) 15)) 20 0))'})
    c.ids = {"pre": pre["id"], "main": main["id"], "sub": sub["id"]}
    return c


def test_details_show_edges_subtasks_actuals_and_the_focus_link(inspected):
    det = inspected.get(f"/planner/task/{inspected.ids['main']}/details").get_json()
    assert [x["title"] for x in det["row"]["blocked_by"]] == ["Clean the dataset"]
    assert det["task"]["subtasks"][0]["title"] == "Problems 1-5"
    assert det["row"]["actual_minutes"] == 35 and det["focus_sessions"] == 1
    assert det["focus_url"] == f"/focus?task_id={inspected.ids['main']}"


def test_details_explain_block_placement_and_rule_traces(inspected):
    det = inspected.get(f"/planner/task/{inspected.ids['main']}/details").get_json()
    block = det["blocks"][0] if det["blocks"] else {}
    assert block.get("task_id") == inspected.ids["sub"]
    assert any("before the deadline" in x for x in block["reasons"])
    assert any("Rule `early-math` +20" in x for x in block["reasons"])
    assert any("Respects rule `no-late-math`" in x for x in block["reasons"])
    names = {(f["rule"], f["kind"]) for f in det["rules"]}
    assert ("no-late-math", "hard") in names and ("early-math", "soft") in names
    assert any(f.get("blocked") and f["message"].startswith("Blocked by rule `no-late-math`") for f in det["rules"])


def test_a_block_in_the_best_hours_says_so(inspected):
    def reasons():
        return inspected.get(f"/planner/task/{inspected.ids['main']}/details").get_json()["blocks"][0]["reasons"]
    inspected.post("/api/intelligence/preferences", json={"peak_start": "14:00", "peak_end": "15:00"})                # it begins at 2 PM
    assert "In your peak focus window (14:00–15:00)." in reasons()
    inspected.post("/api/intelligence/preferences", json={"peak_start": "12:00", "peak_end": "14:00"})
    assert not any("peak focus window" in reason for reason in reasons())


def test_a_block_is_judged_without_its_own_minutes_in_the_load_of_its_day(inspected):
    inspected.post("/api/rules", json={"lisp_code": "(defrule empty-day :soft (state slot) (if (= (slot-load-today state slot) 0) 7 0))"})
    block = inspected.get(f"/planner/task/{inspected.ids['main']}/details").get_json()["blocks"][0]
    assert any("Rule `empty-day` +7" in x for x in block["reasons"])


def test_a_block_of_a_task_that_the_scheduler_does_not_plan_now_is_judged_by_the_tasks_own_fields(inspected, seed):
    """The parent has an open subtask, so only the subtask is planned. An older block of the parent is still there."""
    main, day = inspected.ids["main"], d(1)
    seed.event(inspected.user_id, "Study", f"{day} 20:00:00", f"{day} 21:00:00", source="ai", planner_task_id=main)
    inspected.post("/api/rules", json={"lisp_code": '(defrule big-and-soon :soft (task now) (if (and (= (task-duration task) 100) '
                                                    '(= (task-priority-level task) 2) (< 0 (task-due-in-hours task now) 96)) 9 0))'})
    blocks = inspected.get(f"/planner/task/{main}/details").get_json()["blocks"]
    assert {b["task_id"]: any("Rule `big-and-soon` +9" in x for x in b["reasons"]) for b in blocks} == {main: True, inspected.ids["sub"]: False}


def test_a_block_from_before_a_rule_says_how_to_fix_it_and_a_broken_rule_says_nothing(inspected):
    main = f"/planner/task/{inspected.ids['main']}/details"
    inspected.post("/api/rules", json={"lisp_code": RULES["never_math"]})
    inspected.post("/api/rules", json={"lisp_code": "(defrule always :soft (task) 5)", "priority": 9})
    # Passes the check when it is saved, but fails for a task with exactly this title.
    inspected.post("/api/rules", json={"lisp_code": '(defrule bug :soft (task) (if (string-equal (task-title task) "Problems 1-5") (car 5) 0))', "priority": 8})
    det = inspected.get(main).get_json()
    reasons = det["blocks"][0]["reasons"]
    assert any(x.startswith("Blocked by rule `never-math`") and x.endswith("(placed before this rule existed: a new plan fixes that)") for x in reasons)
    assert not any("bug" in x for x in reasons) and any(f["rule"] == "bug" and "car: 5 is not a list" in f["error"] for f in det["rules"])
    assert sum("`always`" in x for x in reasons) == 1                                       # and doesn't repeat the one before it


def test_rules_are_checked_on_working_days_only_and_up_to_a_limit(inspected, monkeypatch):
    def insights():
        return inspected.get("/planner/insights/rules").get_json()
    whole = insights()
    day = (TODAY + timedelta(days=3)).weekday()
    inspected.post("/api/intelligence/preferences", json={"work_days": [day], "work_start": "08:00", "work_end": "12:00", "block_minutes": 60})
    one_day = insights()
    assert not whole["partial"] and one_day["slots_checked"] == 4 < whole["slots_checked"]
    monkeypatch.setattr(planner_view, "MAX_RULE_EVALS", 3)
    limited = insights()
    assert limited["partial"] is True and sum(f["checked"] for found in limited["tasks"].values() for f in found) <= 3
    assert sum(f["checked"] for found in whole["tasks"].values() for f in found) > 3


def test_rule_insights_roll_subtask_findings_up_to_their_row(inspected):
    ins = inspected.get("/planner/insights/rules").get_json()
    assert {r["name"] for r in ins["rules"]} == {"no-late-math", "early-math"}
    main, sub, pre = (str(inspected.ids[k]) for k in ("main", "sub", "pre"))
    assert main in ins["tasks"] and all(f["task_id"] == int(sub) for f in ins["tasks"][main]) and pre not in ins["tasks"]


def test_view_model_ring_slot_chip_lock_and_daily_load(inspected):
    view = inspected.get("/planner/view").get_json()
    row = next(t for t in view["tasks"] if t["id"] == inspected.ids["main"])
    assert (row["subtask_done"], row["subtask_total"]) == (0, 1) and row["next_block"] and row["next_block"]["label"]
    assert row["blocked_by"][0]["id"] == inspected.ids["pre"]
    assert sum(x["scheduled_minutes"] for x in view["days"]) == 50


def test_no_rules_means_empty_insights_and_details_are_private(client, inspected):
    assert client.get("/planner/insights/rules").get_json() == {"rules": [], "tasks": {}, "warnings": []}
    assert client.get(f"/planner/task/{inspected.ids['main']}/details").status_code == 404


# --------------------------------------------------------------------------- subtasks of subtasks, long lists
@pytest.fixture
def family(client, seed):
    """A project with a step that has a step of its own, one more that was finished last week, and a neighbour."""
    top = seed.task(client.user_id, "Project")
    step = seed.task(client.user_id, "Step", parent_id=top)
    detail = seed.task(client.user_id, "Detail", parent_id=step)
    old = seed.task(client.user_id, "Outline", parent_id=step, completed=1, completed_at="2026-01-05 10:00:00")
    return {"Project": top, "Step": step, "Detail": detail, "Outline": old, "Other": seed.task(client.user_id, "Other")}


def test_rule_insights_of_a_detail_show_on_the_row_of_its_project(client, family):
    client.post("/api/rules", json={"lisp_code": "(defrule early :soft (slot) (if (< (slot-hour slot) 12) 5 0))"})
    found = client.get("/planner/insights/rules").get_json()["tasks"]
    assert {row: [f["task_id"] for f in findings] for row, findings in found.items()} == \
        {str(family["Project"]): [family["Detail"]], str(family["Other"]): [family["Other"]]}


def rows(sql, family, column):
    return {name: sql.scalar(f"SELECT {column} FROM planner_tasks WHERE id = %s", tid) for name, tid in family.items()}


@pytest.mark.parametrize("batch", [False, True])
def test_ticking_a_task_ticks_everything_below_it_and_keeps_old_dates(client, sql, family, batch):
    url, body = ("/planner/batch", {"action": "complete", "task_ids": [family["Project"]]}) if batch else \
        (f"/planner/toggle/{family['Project']}", {})
    assert client.post(url, json=body).status_code == 200
    assert rows(sql, family, "completed") == {"Project": 1, "Step": 1, "Detail": 1, "Outline": 1, "Other": 0}
    assert str(sql.scalar("SELECT completed_at FROM planner_tasks WHERE id = %s", family["Outline"])) == "2026-01-05 10:00:00"
    client.post(f"/planner/toggle/{family['Project']}")
    assert rows(sql, family, "completed") == dict.fromkeys(family, 0)
    assert set(rows(sql, family, "completed_at").values()) == {None}


@pytest.mark.parametrize("batch", [False, True])
def test_deleting_a_task_deletes_everything_below_it(client, sql, family, batch):
    url, body = ("/planner/batch", {"action": "delete", "task_ids": [family["Project"]]}) if batch else \
        (f"/planner/delete/{family['Project']}", {})
    assert client.post(url, json=body).status_code == 200
    assert rows(sql, family, "is_deleted") == {"Project": 1, "Step": 1, "Detail": 1, "Outline": 1, "Other": 0}


# --------------------------------------------------------------------------- undo
@pytest.fixture(params=["one", "batch"])
def act(client, family, request):
    """``act("delete")`` or ``act("complete")`` on the project of ``family``; returns what the answer says about undoing it."""
    def run(action):
        url, body = (f"/planner/{'toggle' if action == 'complete' else action}/{family['Project']}", {}) if request.param == "one" else \
            ("/planner/batch", {"action": action, "task_ids": [family["Project"]]})
        return client.post(url, json=body).get_json()["undo"]
    return run


def state(sql, client):
    return sql("SELECT id, title, completed, completed_at, is_deleted, due_date FROM planner_tasks WHERE user_id = %s ORDER BY id", client.user_id)


@pytest.mark.parametrize("action", ["delete", "complete"])
def test_undo_restores_exactly_what_was_there(client, sql, family, seed, act, action):
    """Ticking the project again to untick it also unticked the step that was finished last week."""
    seed.task(client.user_id, "Thrown away", parent_id=family["Project"], is_deleted=1)
    before = state(sql, client)
    undo = act(action)
    changed = {"Project", "Step", "Detail"} | ({"Outline"} if action == "delete" else set())
    assert undo == {"action": action, "task_ids": sorted(family[name] for name in changed), "created_ids": []}
    assert state(sql, client) != before
    for expected in len(changed), 0:                                # a second click finds nothing left to do
        r = client.post("/planner/undo", json=undo)
        assert (r.status_code, r.get_json()) == (200, {"success": True, "restored": expected})
        assert state(sql, client) == before


@pytest.mark.parametrize("one", [True, False])
def test_undoing_a_tick_takes_the_next_occurrence_back_too(client, sql, one):
    _r, weekly = add(client, title="Reading", recurrence="weekly:mon", due_date=d(0))
    before = state(sql, client)

    def tick():
        url, body = (f"/planner/toggle/{weekly['id']}", {}) if one else ("/planner/batch", {"action": "complete", "task_ids": [weekly["id"]]})
        return client.post(url, json=body).get_json()["undo"]
    undo = tick()
    assert len(undo["created_ids"]) == 1 and len(state(sql, client)) == 2
    client.post("/planner/undo", json=undo)
    assert [t for t in state(sql, client) if not t["is_deleted"]] == before
    again = tick()                                                  # the one it had made is gone, so there is a new one
    assert len(again["created_ids"]) == 1 and again["created_ids"] != undo["created_ids"]
    client.post(f"/planner/toggle/{again['created_ids'][0]}")
    client.post("/planner/undo", json=again)                        # but not if that has been done meanwhile
    assert sql.scalar("SELECT is_deleted FROM planner_tasks WHERE id = %s", again["created_ids"][0]) == 0


def test_a_page_that_is_out_of_date_does_not_reopen_what_another_tab_has_done(client, sql, family):
    url = f"/planner/toggle/{family['Project']}"
    first = client.post(url, json={"completed": True}).get_json()
    before = state(sql, client)
    again = client.post(url, json={"completed": True}).get_json()              # the other tab still shows it as open
    assert first["undo"] and again["undo"] is None and again["task"]["completed"] == 1 and state(sql, client) == before
    client.post(url, json={"completed": False})
    client.post(url, json={"completed": False})
    assert rows(sql, family, "completed") == dict.fromkeys(family, 0)


def test_there_is_nothing_to_undo_about_reopening_or_moving(client, family):
    client.post(f"/planner/toggle/{family['Other']}")
    assert client.post(f"/planner/toggle/{family['Other']}").get_json()["undo"] is None
    assert client.post("/planner/batch", json={"action": "shift_today", "task_ids": [family["Other"]]}).get_json()["undo"] is None


@pytest.mark.parametrize("body", [{}, {"action": "explode", "task_ids": [1]}, {"action": "delete"}, {"action": "delete", "task_ids": []},
                                  {"action": "delete", "task_ids": "1"}, {"action": "delete", "task_ids": ["x"]}, {"action": "complete", "task_ids": [1], "created_ids": [None]},
                                  {"action": "complete", "task_ids": [1], "created_ids": {"a": 1}}, {"action": "delete", "task_ids": [1] * 5001}], ids=str)
def test_undo_checks_what_it_is_sent(client, body):
    r = client.post("/planner/undo", json=body)
    assert (r.status_code, r.get_json()["code"]) == (400, "INVALID_UNDO")


def test_nobody_undoes_somebody_elses_action(client, sql, family, make_client):
    undo = client.post(f"/planner/delete/{family['Project']}").get_json()["undo"]
    stranger = make_client()
    r = stranger.post("/planner/undo", json=undo)
    assert (r.status_code, r.get_json()["code"]) == (404, "TASK_NOT_FOUND")
    mine = stranger.post("/planner/add", json={"title": "Mine"}).get_json()["task"]["id"]
    stranger.post(f"/planner/toggle/{mine}")
    assert stranger.post("/planner/undo", json={"action": "complete", "task_ids": [mine], "created_ids": [family["Other"]]}).status_code == 200
    assert rows(sql, family, "is_deleted") == {"Project": 1, "Step": 1, "Detail": 1, "Outline": 1, "Other": 0}


def test_ticking_several_tasks_at_once_keeps_the_repeating_ones_going(client, sql):
    _r, weekly = add(client, title="Reading", recurrence="weekly:mon", due_date=d(0))
    other = client.post("/planner/add", json={"title": "Once"}).get_json()["task"]
    for _ in range(2):                                              # the second time nothing is left to do
        client.post("/planner/batch", json={"action": "complete", "task_ids": [weekly["id"], other["id"]]})
    left = sql("SELECT title, completed FROM planner_tasks WHERE user_id = %s AND completed = 0", client.user_id)
    assert left == [{"title": "Reading", "completed": 0}]


def test_subtasks_have_a_deepest_level(client):
    parent = client.post("/planner/add", json={"title": "Level 0"}).get_json()["task"]["id"]
    for level in range(1, planner.MAX_SUBTASK_LEVELS + 1):
        r = client.post("/planner/subtask/add", json={"parent_id": parent, "title": f"Level {level}"})
        assert r.status_code == 201
        parent = r.get_json()["task"]["id"]
    r = client.post("/planner/subtask/add", json={"parent_id": parent, "title": "One too many"})
    assert (r.status_code, r.get_json()["code"]) == (400, "TOO_DEEP")


def test_a_very_deep_task_from_before_the_limit_still_opens(client, sql):
    """1,200 levels used to end in a RecursionError on every Planner page."""
    top = sql.insert("planner_tasks", user_id=client.user_id, title="Top")
    sql("""INSERT INTO planner_tasks (id, user_id, title, parent_id)
           SELECT %s + n, %s, 'Level ' || n, %s + n - 1 FROM generate_series(1, 1200) n""", top, client.user_id, top)
    sql("SELECT setval(pg_get_serial_sequence('planner_tasks', 'id'), %s)", top + 1200)
    task, depth = client.get("/planner").get_json()["tasks"][0], 0
    while task["subtasks"]:
        task, depth = task["subtasks"][0], depth + 1
    assert depth == 1200 and client.raw.get("/planner").status_code == 200
    assert client.get(f"/planner/task/{top}/details").status_code == 200
    assert client.post(f"/planner/toggle/{top}").status_code == 200


def test_the_number_of_queries_does_not_grow_with_the_number_of_tasks(client, sql, statements):
    ids, sent = [], []
    for total in (3, 40):
        while len(ids) < total:
            ids.append(sql.insert("planner_tasks", user_id=client.user_id, title=f"Task {len(ids)}"))
            sql.insert("planner_tasks", user_id=client.user_id, title="Step", parent_id=ids[-1])
        statements.clear()
        assert len(client.get("/planner").get_json()["tasks"]) == total
        page = len(statements)
        assert client.post("/planner/reorder", json={"ordered_ids": ids[::-1]}).status_code == 200
        sent.append((page, len(statements) - page))
    assert sent[0] == sent[1]
    order = [r["id"] for r in sql("SELECT id FROM planner_tasks WHERE user_id = %s AND parent_id IS NULL ORDER BY sort_order", client.user_id)]
    assert order == ids[::-1]

"""Conflict-safe AI revisions (3-way undo/restore) over HTTP + PostgreSQL: undo/restore without
edits, a manual edit after the AI change is a conflict that is never silently overwritten
(keep_manual / overwrite), user scoping, linked study blocks removed and restored with their
task, retention, and Undo racing a concurrent manual edit + AI rebalance."""
import threading
from datetime import datetime, timedelta, timezone

import pytest

import db
import revisions
from support.dbtools import ended_or_waiting


def ai_task(c, title="Essay draft", due="2030-01-10"):
    r = c.post("/planner/accept-proposal", json={"title": title, "subject": "English", "estimated_minutes": 90,
                                                 "priority": 2, "due_date": due})
    return r.get_json()["task_id"], r.get_json()["revision_id"]


def soon(days):
    return (datetime.now(timezone.utc) + timedelta(days=days)).date().isoformat()


def deleted(sql, table, row_id):
    return sql.scalar(f"SELECT is_deleted FROM {table} WHERE id = %s", row_id)


def test_undo_and_restore_without_manual_edits(client, sql):
    task_id, rev_id = ai_task(client)
    chk = client.get(f"/api/intelligence/revisions/{rev_id}/check").get_json()
    assert chk["conflicts"] == [] and chk["changes"] == 1
    r = client.post(f"/api/intelligence/revisions/{rev_id}/undo", json={})
    assert r.status_code == 200 and deleted(sql, "planner_tasks", task_id) == 1
    revs = client.get("/api/intelligence/revisions").get_json()["revisions"]
    assert revs[0]["id"] == rev_id and revs[0]["status"] == "undone"
    assert client.post(f"/api/intelligence/revisions/{rev_id}/restore", json={}).status_code == 200
    assert deleted(sql, "planner_tasks", task_id) == 0


def test_a_manual_edit_after_the_ai_change_is_a_conflict_never_silently_overwritten(client, sql, app):
    task_id = client.post("/planner/add", json={"title": "Lab report", "estimated_minutes": 60, "priority": 2,
                                                "due_date": "2030-02-01"}).get_json()["task"]["id"]
    with app.app_context():
        conn = db.get_db()
        rec = revisions.RevisionRecorder(conn, client.user_id, "rebalance", "AI moved deadline")
        before = rec.capture("task", [task_id])[task_id]
        conn.execute("UPDATE planner_tasks SET due_date = %s, estimated_minutes = %s WHERE id = %s", ("2030-01-25", 120, task_id))
        rec.updated("task", task_id, before)
        rev_id = rec.finish()
        conn.commit()
    item = sql.one("SELECT * FROM ai_revision_items WHERE revision_id = %s", rev_id)
    assert item["before_checksum"] and item["after_checksum"] and item["before_checksum"] != item["after_checksum"]
    assert item["before_snapshot"]["due_date"] == "2030-02-01"
    assert item["after_snapshot"]["estimated_minutes"] == 120 and item["entity_updated_at"]

    client.post(f"/planner/update/{task_id}", json={"title": "Lab report (final)", "estimated_minutes": 120,
                                                    "priority": 1, "due_date": "2030-01-25"})
    r = client.post(f"/api/intelligence/revisions/{rev_id}/undo", json={})
    body = r.get_json()
    conflict = body["conflicts"][0]
    assert r.status_code == 409 and body["code"] == "REVISION_CONFLICT"
    assert conflict["entity_id"] == task_id and {"title", "priority"} <= set(conflict["changed_fields"])
    assert conflict["current"]["title"] == "Lab report (final)" and conflict["target"]["due_date"] == "2030-02-01"
    assert conflict["options"] == ["keep_manual", "overwrite"]
    assert sql.one("SELECT title, due_date FROM planner_tasks WHERE id = %s", task_id) == {
        "title": "Lab report (final)", "due_date": "2030-01-25"}                       # nothing written

    r = client.post(f"/api/intelligence/revisions/{rev_id}/undo", json={"resolutions": {str(conflict["item_id"]): "keep_manual"}})
    assert r.status_code == 200 and r.get_json()["kept_manual"] == 1
    assert sql.scalar("SELECT title FROM planner_tasks WHERE id = %s", task_id) == "Lab report (final)"
    assert sql.scalar("SELECT status FROM ai_revisions WHERE id = %s", rev_id) == "partially_undone"


def test_overwrite_applies_the_snapshot(client, sql):
    task_id, rev_id = ai_task(client, "Read chapter 5")
    client.post(f"/planner/update/{task_id}", json={"title": "Read chapter 5 + notes", "estimated_minutes": 45})
    conflicts = client.post(f"/api/intelligence/revisions/{rev_id}/undo", json={}).get_json()["conflicts"]
    r = client.post(f"/api/intelligence/revisions/{rev_id}/undo", json={"resolutions": {conflicts[0]["item_id"]: "overwrite"}})
    assert r.status_code == 200 and r.get_json()["changed"] == 1 and deleted(sql, "planner_tasks", task_id) == 1


def test_an_unknown_resolution_is_rejected(client):
    task_id, rev_id = ai_task(client, "Quiz prep")
    client.post(f"/planner/update/{task_id}", json={"title": "Quiz prep v2", "estimated_minutes": 45})
    conflicts = client.post(f"/api/intelligence/revisions/{rev_id}/undo", json={}).get_json()["conflicts"]
    r = client.post(f"/api/intelligence/revisions/{rev_id}/undo", json={"resolutions": {conflicts[0]["item_id"]: "yolo"}})
    assert r.status_code in (400, 409)


def test_revisions_are_user_scoped(make_client):
    alice, bob = make_client(), make_client()
    _t, rev_id = ai_task(alice)
    assert bob.post(f"/api/intelligence/revisions/{rev_id}/undo", json={}).status_code == 404
    assert bob.get(f"/api/intelligence/revisions/{rev_id}/check").status_code == 404
    assert bob.post(f"/api/intelligence/revisions/{rev_id}/restore", json={}).status_code == 404
    assert bob.get("/api/intelligence/revisions").get_json()["revisions"] == []


def test_undo_removes_linked_study_blocks_and_restore_brings_them_back(client, sql):
    task_id, rev_id = ai_task(client, "Biology essay", soon(5))
    plan = client.post("/api/intelligence/rebalance", json={"time_budget_ms": 250}).get_json()
    client.post("/api/intelligence/rebalance/apply", json={"proposal_id": plan["proposal_id"]})
    linked = [r["id"] for r in sql("SELECT id FROM events WHERE user_id = %s AND planner_task_id = %s AND is_deleted = 0",
                                   client.user_id, task_id)]
    assert len(linked) >= 1
    r = client.post(f"/api/intelligence/revisions/{rev_id}/undo", json={})
    assert r.status_code == 200 and r.get_json()["linked_blocks_removed"] == len(linked)
    assert all(deleted(sql, "events", e) == 1 for e in linked)
    hist = next(x for x in client.get("/api/intelligence/revisions").get_json()["revisions"] if x["id"] == rev_id)
    assert hist["linked_blocks"] == len(linked) and hist["changes"] == [{"entity_type": "task", "action": "create", "n": 1}]
    r = client.post(f"/api/intelligence/revisions/{rev_id}/restore", json={})
    assert r.status_code == 200 and deleted(sql, "planner_tasks", task_id) == 0
    assert all(deleted(sql, "events", e) == 0 for e in linked)
    r = client.post(f"/api/intelligence/revisions/{rev_id}/undo", json={})
    assert r.status_code == 200 and all(deleted(sql, "events", e) == 1 for e in linked)
    assert sql.scalar("SELECT COUNT(*) FROM ai_revision_items WHERE revision_id = %s AND is_cascade", rev_id) == len(linked)


def test_revisions_are_pruned_to_the_latest_rows_per_user(client, sql):
    sql("INSERT INTO ai_revisions (user_id, kind, summary) SELECT %s, 'rebalance', 'old' FROM generate_series(1, %s)",
        client.user_id, revisions.REVISIONS_KEEP + 5)
    ai_task(client, "Newest")
    assert sql.scalar("SELECT COUNT(*) FROM ai_revisions WHERE user_id = %s", client.user_id) == revisions.REVISIONS_KEEP
    assert client.get("/api/intelligence/revisions").get_json()["revisions"][0]["summary"].startswith("Syllabix AI added task")


# --------------------------------------------------------------------------- undo vs. a concurrent manual edit
def _local(dt):
    return dt.strftime("%Y-%m-%dT%H:%M")


def test_undo_never_clobbers_a_manual_edit_made_while_the_ai_was_rebalancing(make_client, sql):
    """Run 1 schedules blocks. Then, at the same moment, the student drags one of them by hand and
    a second AI rebalance runs. Whatever order PostgreSQL serialises those in, undoing run 1 must
    report the dragged block as a conflict and keep the student's time unless they say overwrite."""
    c = make_client()
    c.post("/planner/add", json={"title": "Project", "estimated_minutes": 180, "due_date": soon(6)})
    first = c.post("/api/intelligence/rebalance", json={"time_budget_ms": 250}).get_json()
    run1 = c.post("/api/intelligence/rebalance/apply", json={"proposal_id": first["proposal_id"]}).get_json()
    block = sql.one("SELECT id FROM events WHERE user_id = %s AND source = 'ai' AND is_deleted = 0 ORDER BY id LIMIT 1",
                    c.user_id)["id"]
    target = (datetime.now(timezone.utc) + timedelta(days=20)).replace(hour=20, minute=0, second=0, microsecond=0)
    second = c.post("/api/intelligence/rebalance", json={"time_budget_ms": 250}).get_json()
    results = {}

    def drag():
        results["drag"] = c.other_device().post(f"/api/calendar/events/update/{block}", json={
            "title": "Project (moved by me)", "start_time": _local(target), "end_time": _local(target + timedelta(hours=1))})

    def rebalance():
        results["ai"] = c.other_device().post("/api/intelligence/rebalance/apply", json={"proposal_id": second["proposal_id"]})

    threads = [threading.Thread(target=drag), threading.Thread(target=rebalance)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert results["drag"].status_code == 200, results["drag"].get_json()
    assert results["ai"].status_code in (200, 409)                  # 409 PLAN_STALE when the drag landed first
    manual = sql.one("SELECT title, start_time, is_deleted FROM events WHERE id = %s", block)
    assert manual["is_deleted"] == 0 and manual["title"] == "Project (moved by me)"

    undo = c.post(f"/api/intelligence/revisions/{run1['revision_id']}/undo", json={})
    assert undo.status_code == 409 and undo.get_json()["code"] == "REVISION_CONFLICT"
    conflicted = {x["entity_id"]: x for x in undo.get_json()["conflicts"]}
    assert block in conflicted
    assert sql.one("SELECT title, start_time FROM events WHERE id = %s", block) == {
        "title": manual["title"], "start_time": manual["start_time"]}                    # a 409 writes nothing
    keep = {str(x["item_id"]): "keep_manual" for x in undo.get_json()["conflicts"]}
    done = c.post(f"/api/intelligence/revisions/{run1['revision_id']}/undo", json={"resolutions": keep})
    assert done.status_code == 200
    after = sql.one("SELECT title, start_time, is_deleted FROM events WHERE id = %s", block)
    assert (after["title"], after["start_time"], after["is_deleted"]) == (manual["title"], manual["start_time"], 0)


# --------------------------------------------------------------------------- repeated, late and partial undos
def undo(c, rev_id, **body):
    return c.post(f"/api/intelligence/revisions/{rev_id}/undo", json=body)


def restore(c, rev_id, **body):
    return c.post(f"/api/intelligence/revisions/{rev_id}/restore", json=body)


def status(sql, rev_id):
    return sql.scalar("SELECT status FROM ai_revisions WHERE id = %s", rev_id)


def edit(c, task_id, title):
    assert c.post(f"/planner/update/{task_id}", json={"title": title, "estimated_minutes": 45}).status_code == 200


def test_undoing_or_restoring_twice_changes_nothing_the_second_time(client, sql):
    task_id, rev_id = ai_task(client)
    assert [undo(client, rev_id).get_json()["changed"] for _ in range(2)] == [1, 0]
    assert deleted(sql, "planner_tasks", task_id) == 1 and status(sql, rev_id) == "undone"
    assert [restore(client, rev_id).get_json()["changed"] for _ in range(2)] == [1, 0]
    assert deleted(sql, "planner_tasks", task_id) == 0 and status(sql, rev_id) == "applied"


def test_two_undos_at_the_same_moment_remove_everything_exactly_once(client, sql, meet, at_once):
    task_id, rev_id = ai_task(client, "Biology essay", soon(5))
    plan = client.post("/api/intelligence/rebalance", json={"time_budget_ms": 250}).get_json()
    client.post("/api/intelligence/rebalance/apply", json={"proposal_id": plan["proposal_id"]})
    blocks = sql.scalar("SELECT COUNT(*) FROM events WHERE user_id = %s AND is_deleted = 0", client.user_id)
    meet(revisions, "plan_revert", patience=0.4)           # the schedule lock must keep the second one out of here
    answers = at_once(*[lambda: undo(client.other_device(), rev_id) for _ in range(2)])
    assert [r.status_code for r in answers] == [200, 200]
    assert sorted(r.get_json()["changed"] for r in answers) == [0, 1]
    assert sorted(r.get_json()["linked_blocks_removed"] for r in answers) == [0, blocks]
    assert sql.scalar("SELECT COUNT(*) FROM ai_revision_items WHERE revision_id = %s AND is_cascade", rev_id) == blocks
    assert restore(client, rev_id).status_code == 200 and deleted(sql, "planner_tasks", task_id) == 0


def test_undo_after_the_student_deleted_the_task_themselves(client, sql):
    task_id, rev_id = ai_task(client)
    client.post(f"/planner/delete/{task_id}")
    r = undo(client, rev_id)
    assert r.status_code == 200 and r.get_json()["changed"] == 0 and status(sql, rev_id) == "undone"
    assert restore(client, rev_id).status_code == 200 and deleted(sql, "planner_tasks", task_id) == 0


def test_a_task_that_was_deleted_for_good_never_blocks_undo_or_restore(client, sql):
    task_id, rev_id = ai_task(client)
    client.post(f"/planner/delete/{task_id}")
    assert client.post("/api/settings/data/completed-tasks", json={"confirm": True}).status_code == 200
    assert sql("SELECT id FROM planner_tasks WHERE id = %s", task_id) == []
    assert undo(client, rev_id).status_code == 200 and restore(client, rev_id).status_code == 200
    assert sql("SELECT id FROM planner_tasks WHERE id = %s", task_id) == []


def test_each_conflict_is_resolved_on_its_own(client, sql):
    r = client.post("/planner/accept-proposal", json={"proposed_tasks": [{"title": "Mine"}, {"title": "Yours"}, {"title": "Untouched"}]})
    mine, yours, untouched = r.get_json()["task_ids"]
    rev_id = r.get_json()["revision_id"]
    edit(client, mine, "Mine, edited")
    edit(client, yours, "Yours, edited")
    by_task = {c["entity_id"]: str(c["item_id"]) for c in undo(client, rev_id).get_json()["conflicts"]}
    assert set(by_task) == {mine, yours}
    half = undo(client, rev_id, resolutions={by_task[mine]: "keep_manual"})
    assert half.status_code == 409 and [c["entity_id"] for c in half.get_json()["conflicts"]] == [yours]
    assert deleted(sql, "planner_tasks", untouched) == 0                                # still nothing written
    r = undo(client, rev_id, resolutions={by_task[mine]: "keep_manual", by_task[yours]: "overwrite"}).get_json()
    assert (r["changed"], r["kept_manual"]) == (2, 1) and status(sql, rev_id) == "partially_undone"
    assert [deleted(sql, "planner_tasks", t) for t in (mine, yours, untouched)] == [0, 1, 1]
    assert sql.scalar("SELECT title FROM planner_tasks WHERE id = %s", mine) == "Mine, edited"


def test_restore_also_stops_at_a_manual_edit(client, sql, app):
    task_id = client.post("/planner/add", json={"title": "Lab report", "due_date": "2030-02-01"}).get_json()["task"]["id"]
    with app.app_context():
        conn = db.get_db()
        rec = revisions.RevisionRecorder(conn, client.user_id, "rebalance", "AI moved the deadline")
        before = rec.capture("task", [task_id])[task_id]
        conn.execute("UPDATE planner_tasks SET due_date = '2030-01-25' WHERE id = %s", (task_id,))
        rec.updated("task", task_id, before)
        rev_id = rec.finish()
        conn.commit()
    assert undo(client, rev_id).status_code == 200
    client.post(f"/planner/update/{task_id}", json={"title": "Lab report", "due_date": "2030-03-01"})
    check = client.get(f"/api/intelligence/revisions/{rev_id}/check?direction=restore").get_json()
    assert check["changes"] == 0 and check["conflicts"][0]["changed_fields"] == ["due_date"]
    r = restore(client, rev_id)
    assert r.status_code == 409 and sql.scalar("SELECT due_date FROM planner_tasks WHERE id = %s", task_id) == "2030-03-01"
    r = restore(client, rev_id, resolutions={r.get_json()["conflicts"][0]["item_id"]: "overwrite"})
    assert r.status_code == 200 and sql.scalar("SELECT due_date FROM planner_tasks WHERE id = %s", task_id) == "2030-01-25"


def test_malformed_resolutions_never_count_as_consent(client, sql):
    task_id, rev_id = ai_task(client)
    edit(client, task_id, "Edited by hand")
    for junk in ({"first": "overwrite"}, {"-1": "overwrite"}, {"": None}):
        assert undo(client, rev_id, resolutions=junk).status_code == 409, junk
    for junk in (["overwrite"], "overwrite", 7):
        r = undo(client, rev_id, resolutions=junk)
        assert r.status_code == 400 and r.get_json()["code"] == "VALIDATION_ERROR", junk
    assert client.get(f"/api/intelligence/revisions/{rev_id}/check?direction=sideways").status_code == 400
    assert deleted(sql, "planner_tasks", task_id) == 0 and status(sql, rev_id) == "applied"


def ai_rename(app, user_id, task_id, title):
    """An AI change of a task's title, as one revision."""
    with app.app_context():
        conn = db.get_db()
        rec = revisions.RevisionRecorder(conn, user_id, "rebalance", "Renamed")
        before = rec.capture("task", [task_id])[task_id]
        conn.execute("UPDATE planner_tasks SET title = %s WHERE id = %s", (title, task_id))
        rec.updated("task", task_id, before)
        rev_id = rec.finish()
        conn.commit()
    return rev_id


def test_an_edit_saved_while_undo_is_deciding_is_not_overwritten(client, app, sql, seed, monkeypatch):
    task_id = seed.task(client.user_id, "Original")
    rev_id = ai_rename(app, client.user_id, task_id, "Renamed by AI")
    other, real, threads = client.other_device(), revisions.plan_revert, []

    def plan(*args):
        found = real(*args)                 # no conflict so far ...
        threads.append(threading.Thread(target=edit, args=(other, task_id, "Renamed by me")))
        threads[0].start()                  # ... and now the student presses Save in another tab
        ended_or_waiting(threads[0], sql)
        return found
    monkeypatch.setattr(revisions, "plan_revert", plan)
    assert undo(client, rev_id).status_code == 200
    threads[0].join(10)
    assert sql.scalar("SELECT title FROM planner_tasks WHERE id = %s", task_id) == "Renamed by me"


def test_an_edit_of_a_task_that_undo_is_removing_is_not_reported_as_saved(client, sql, monkeypatch):
    task_id, rev_id = ai_task(client)
    other, real, answers = client.other_device(), revisions.plan_revert, []

    def plan(*args):
        found = real(*args)
        thread = threading.Thread(target=lambda: answers.append(
            other.post(f"/planner/update/{task_id}", json={"title": "Too late"})))
        thread.start()
        ended_or_waiting(thread, sql)
        answers.append(thread)
        return found
    monkeypatch.setattr(revisions, "plan_revert", plan)
    assert undo(client, rev_id).status_code == 200
    answers[0].join(10)
    assert answers[1].status_code == 404 and deleted(sql, "planner_tasks", task_id) == 1


@pytest.mark.parametrize("direction", [undo, restore])
def test_a_parent_that_is_gone_for_good_does_not_stop_undo_or_restore(client, app, sql, seed, direction):
    """Clearing the sample data deletes a parent task and keeps the student's own subtask."""
    parent = seed.task(client.user_id, "Sample project")
    task_id = seed.task(client.user_id, "My step", parent_id=parent)
    rev_id = ai_rename(app, client.user_id, task_id, "Renamed by AI")
    if direction is restore:
        assert undo(client, rev_id).status_code == 200
    sql("UPDATE planner_tasks SET parent_id = NULL WHERE id = %s", task_id)
    sql("DELETE FROM planner_tasks WHERE id = %s", parent)
    r = direction(client, rev_id)
    assert r.status_code == 200 and r.get_json()["changed"] == 1
    assert sql.one("SELECT title, parent_id FROM planner_tasks WHERE id = %s", task_id) == {
        "title": "My step" if direction is undo else "Renamed by AI", "parent_id": None}


@pytest.mark.parametrize("direction", [undo, restore])
def test_a_change_to_a_task_that_is_gone_for_good_leaves_nothing_to_decide(client, app, sql, seed, direction):
    """Clearing the sample data deletes rows that the AI has changed. "Keep mine or overwrite?" is no question then."""
    gone, kept = seed.task(client.user_id, "Sample essay"), seed.task(client.user_id, "My essay")
    revs = [ai_rename(app, client.user_id, task, "Renamed by AI") for task in (gone, kept)]
    sql("UPDATE ai_revision_items SET revision_id = %s WHERE revision_id = %s", revs[0], revs[1])         # one change of both
    if direction is restore:
        assert undo(client, revs[0]).status_code == 200
    sql("DELETE FROM planner_tasks WHERE id = %s", gone)
    r = direction(client, revs[0])
    assert r.status_code == 200 and r.get_json()["changed"] == 1
    assert sql("SELECT id, title FROM planner_tasks WHERE user_id = %s", client.user_id) == [
        {"id": kept, "title": "My essay" if direction is undo else "Renamed by AI"}]


def test_a_block_whose_task_is_gone_for_good_can_still_be_undone(client, app, sql, seed):
    task_id = seed.task(client.user_id, "Essay")
    event = seed.event(client.user_id, "Study: Essay", "2030-01-10 10:00:00", "2030-01-10 11:00:00", planner_task_id=task_id)
    with app.app_context():
        conn = db.get_db()
        rec = revisions.RevisionRecorder(conn, client.user_id, "rebalance", "Moved")
        before = rec.capture("event", [event])[event]
        conn.execute("UPDATE events SET start_time = '2030-01-11 10:00:00', end_time = '2030-01-11 11:00:00' WHERE id = %s", (event,))
        rec.updated("event", event, before)
        rev_id = rec.finish()
        conn.commit()
    sql("DELETE FROM planner_tasks WHERE id = %s", task_id)
    assert undo(client, rev_id).status_code == 200
    assert sql.one("SELECT start_time, planner_task_id FROM events WHERE id = %s", event) == {
        "start_time": "2030-01-10 10:00:00", "planner_task_id": None}


def test_the_history_takes_two_queries_however_long_it_is(client, statements):
    for n in range(4):
        _task, rev_id = ai_task(client, f"Task {n}")
        undo(client, rev_id)
    statements.clear()
    listed = client.get("/api/intelligence/revisions").get_json()["revisions"]
    assert [r["changes"] for r in listed] == [[{"entity_type": "task", "action": "create", "n": 1}]] * 4
    assert sum("ai_revision" in s for s in statements) == 2

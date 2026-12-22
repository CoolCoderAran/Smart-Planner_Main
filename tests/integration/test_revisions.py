"""Conflict-safe AI revisions (3-way undo/restore) over HTTP + PostgreSQL: undo/restore without
edits, a manual edit after the AI change is a conflict that is never silently overwritten
(keep_manual / overwrite), user scoping, linked study blocks removed and restored with their
task, retention, and Undo racing a concurrent manual edit + AI rebalance."""
import threading
from datetime import datetime, timedelta, timezone

import db
import revisions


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
        before = rec.capture("task", task_id)
        conn.execute("UPDATE planner_tasks SET due_date = %s, estimated_minutes = %s WHERE id = %s", ("2030-01-25", 120, task_id))
        rec.updated("task", task_id, before)
        rev_id = rec.finish()
        conn.commit()
    item = sql.one("SELECT * FROM ai_revision_items WHERE revision_id = %s", rev_id)
    assert item["before_checksum"] and item["after_checksum"] and item["before_checksum"] != item["after_checksum"]
    assert revisions.load_json(item["before_snapshot"])["due_date"] == "2030-02-01"
    assert revisions.load_json(item["after_snapshot"])["estimated_minutes"] == 120 and item["entity_updated_at"]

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

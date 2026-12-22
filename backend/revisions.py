"""Conflict-safe AI revisions with undo/restore and calendar-sync reconciliation.

Every AI change (rebalance apply, syllabus ingest, chat-applied proposals) records one
``ai_revisions`` row plus one ``ai_revision_items`` row per touched entity, holding:

* ``before_snapshot`` / ``after_snapshot``: tracked fields at change time (JSONB),
* ``before_checksum`` / ``after_checksum``: SHA-256 of those fields,
* ``entity_updated_at``: the entity's ``updated_at`` right after the change.

Undo moves an entity from its *after* state back to *before*; restore moves it from *before*
to *after*. Both run a 3-way check first: ``base`` (the state we expect to be leaving),
``current`` (live row) and ``target``. If ``current`` no longer matches ``base`` the student
edited it after the AI run, so the item is returned as a conflict and nothing is written until
the caller picks ``keep_manual`` or ``overwrite`` for it.

Cascade: when undo (or restore) removes a task, its future Syllabix study blocks go with it,
even ones a later rebalance created. Each such block is soft-deleted through the outbox and
recorded as an extra ``is_cascade`` item of the SAME revision, already in the reverted state
(before = deleted, after = live). Restore then brings the blocks back with the same 3-way check
as every other item, and a second undo removes them again. Dependency rows are not snapshotted:
they reference tasks, and every reader filters out deleted tasks, so they follow their tasks.

Calendar reconciliation: every event write goes through ``calendar_engine.after_local_change``
(the same outbox the calendar UI uses), so an event synced to Google, Outlook or iCloud is
PATCHed or DELETEd on the provider by ``push_pending`` instead of being orphaned. Read-only
sources (ICS feeds, read-only connections) and sample rows are left to the engine's own rules.
Callers commit, then call ``calendar_engine.schedule_push(user_id)`` when ``needs_push`` is set.
"""
from __future__ import annotations

import hashlib
import json
from datetime import date, datetime, timezone

from psycopg.types.json import Jsonb

import calendar_engine
from scheduling_data import STUDY_BLOCK_SOURCES

TASK_FIELDS = (
    "title", "subject", "notes", "due_date", "due_time", "estimated_minutes",
    "priority", "difficulty", "completed", "is_deleted", "parent_id",
)
EVENT_FIELDS = (
    "title", "description", "location", "start_time", "end_time", "is_all_day", "is_deleted",
    "planner_task_id", "source",
)
_TABLES = {"task": ("planner_tasks", TASK_FIELDS), "event": ("events", EVENT_FIELDS)}
_TASK_LINK = {"task": "parent_id", "event": "planner_task_id"}

REVISIONS_KEEP = 100        # per user, newest first (older ones can no longer be undone)

KEEP_MANUAL = "keep_manual"
OVERWRITE = "overwrite"


class ConflictError(Exception):
    def __init__(self, conflicts):
        super().__init__(f"{len(conflicts)} conflict(s) need a decision")
        self.conflicts = conflicts


def _utcnow():
    return datetime.now(timezone.utc)


def _norm(value):
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return value


def to_jsonable(value):
    """JSON-safe copy (datetimes become ISO strings) for JSONB columns and API responses."""
    return None if value is None else json.loads(json.dumps(value, default=_norm))


def jsonb(value):
    return None if value is None else Jsonb(to_jsonable(value))


def load_json(value):
    if value is None or isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return None


def snapshot(conn, entity_type, entity_id, user_id):
    table, fields = _TABLES[entity_type]
    row = conn.execute(
        f"SELECT {', '.join(fields)}, updated_at FROM {table} WHERE id = %s AND user_id = %s",
        (entity_id, user_id),
    ).fetchone()
    if row is None:
        return None
    snap = {f: _norm(row[f]) for f in fields}
    snap["_updated_at"] = row["updated_at"]
    return snap


def checksum(snap):
    if snap is None:
        return None
    payload = {k: _norm(v) for k, v in snap.items() if not k.startswith("_")}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


def _matches(current, expected):
    """Does the live row equal an expected snapshot? ``None`` = absent/deleted."""
    if expected is None:
        return current is None or bool(current.get("is_deleted"))
    if current is None:
        return False
    return checksum(current) == checksum(expected)


def _diff(current, expected):
    if current is None or expected is None:
        return []
    return [k for k in current
            if not k.startswith("_") and _norm(current.get(k)) != _norm(expected.get(k))]


# ---------------------------------------------------------------------------
# Recording
# ---------------------------------------------------------------------------

class RevisionRecorder:
    """Collects entity changes made inside one transaction.

    Usage::

        rec = RevisionRecorder(conn, user_id, "rebalance", "Rebalanced 6 blocks")
        before = rec.capture("event", event_id)   # before an update/delete
        ... mutate ...
        rec.updated("event", event_id, before)
        rec.created("task", new_id)
        revision_id = rec.finish()                 # same transaction; caller commits
    """

    def __init__(self, conn, user_id, kind, summary=""):
        self.conn = conn
        self.user_id = user_id
        self.kind = kind
        self.items = []
        self.revision_id = conn.execute(
            "INSERT INTO ai_revisions (user_id, kind, summary, created_at) "
            "VALUES (%s, %s, %s, %s) RETURNING id",
            (user_id, kind, summary[:500], _utcnow()),
        ).fetchone()["id"]

    def capture(self, entity_type, entity_id):
        return snapshot(self.conn, entity_type, entity_id, self.user_id)

    def created(self, entity_type, entity_id):
        self.items.append((entity_type, entity_id, "create", None))

    def updated(self, entity_type, entity_id, before):
        self.items.append((entity_type, entity_id, "update", before))

    def deleted(self, entity_type, entity_id, before):
        self.items.append((entity_type, entity_id, "delete", before))

    def discard(self):
        """Drop the revision row when nothing changed (keeps History free of no-op entries)."""
        self.conn.execute("DELETE FROM ai_revisions WHERE id = %s", (self.revision_id,))
        self.items = []
        self.revision_id = None

    def finish(self, summary=None):
        for entity_type, entity_id, action, before in self.items:
            after = snapshot(self.conn, entity_type, entity_id, self.user_id)
            self.conn.execute(
                """INSERT INTO ai_revision_items
                       (revision_id, entity_type, entity_id, action,
                        before_snapshot, after_snapshot, before_checksum, after_checksum,
                        entity_updated_at)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (
                    self.revision_id, entity_type, entity_id, action,
                    jsonb(before), jsonb(after), checksum(before), checksum(after),
                    after.get("_updated_at") if after else None,
                ),
            )
        if summary is not None:
            self.conn.execute("UPDATE ai_revisions SET summary = %s WHERE id = %s",
                              (summary[:500], self.revision_id))
        self.conn.execute(
            """DELETE FROM ai_revisions WHERE user_id = %s AND id NOT IN
                   (SELECT id FROM ai_revisions WHERE user_id = %s ORDER BY id DESC LIMIT %s)""",
            (self.user_id, self.user_id, REVISIONS_KEEP),
        )
        return self.revision_id


# ---------------------------------------------------------------------------
# Calendar reconciliation (through the provider-agnostic outbox)
# ---------------------------------------------------------------------------

def reconcile_event(conn, user_id, event_id, op):
    """Queue the outbound change for one event. Returns True if a push is needed.

    ``op`` is 'create', 'update' or 'delete'. For a synced event this marks it
    sync_status='pending' (or tombstones it), and push_pending then calls the provider's
    push_update / push_delete. Local-only events and read-only sources are no-ops.
    """
    return bool(calendar_engine.after_local_change(conn, user_id, event_id, op))


def _revive_event(conn, user_id, event_id):
    """An undone delete brings an event back. If the remote copy was already deleted
    (tombstone pushed), drop the stale remote identity so the outbox re-creates it on the same
    connection instead of PATCHing a 404. If the delete was still queued, the remote copy
    still exists and a normal update reconciles it."""
    row = conn.execute(
        "SELECT external_id, sync_status FROM events WHERE id = %s AND user_id = %s",
        (event_id, user_id),
    ).fetchone()
    if row and row["external_id"] and row["sync_status"] != "pending":
        conn.execute(
            """UPDATE events SET external_id = NULL, etag = NULL, google_event_id = NULL,
                      remote_modified_at = NULL, deleted_at = NULL
                WHERE id = %s AND user_id = %s""",
            (event_id, user_id),
        )
    else:
        conn.execute("UPDATE events SET deleted_at = NULL WHERE id = %s AND user_id = %s",
                     (event_id, user_id))


# ---------------------------------------------------------------------------
# Undo / restore
# ---------------------------------------------------------------------------

def list_revisions(conn, user_id, limit=20):
    revs = [dict(r) for r in conn.execute(
        """SELECT id, kind, summary, status, created_at, reverted_at
             FROM ai_revisions WHERE user_id = %s
            ORDER BY id DESC LIMIT %s""",
        (user_id, limit),
    ).fetchall()]
    by_id = {rev["id"]: rev for rev in revs}
    for rev in revs:
        rev["changes"], rev["linked_blocks"] = [], 0
    for c in conn.execute(
        """SELECT revision_id, is_cascade, entity_type, action, COUNT(*) AS n FROM ai_revision_items
            WHERE revision_id = ANY(%s)
            GROUP BY revision_id, is_cascade, entity_type, action ORDER BY entity_type, action""",
        (list(by_id),),
    ).fetchall():
        if c["is_cascade"]:
            by_id[c["revision_id"]]["linked_blocks"] += c["n"]
        else:
            by_id[c["revision_id"]]["changes"].append({k: c[k] for k in ("entity_type", "action", "n")})
    return to_jsonable(revs)


def _items(conn, user_id, revision_id):
    """The items with their snapshots loaded. A link to a task that no longer exists at all (it was
    cleared with the sample data, say) is dropped: it can't be written back, and isn't a conflict."""
    items = [dict(r) for r in conn.execute(
        "SELECT * FROM ai_revision_items WHERE revision_id = %s ORDER BY id", (revision_id,)
    ).fetchall()]
    links = []
    for item in items:
        for side in ("before", "after"):
            item[side] = load_json(item[f"{side}_snapshot"])
            if item[side] and item[side].get(_TASK_LINK[item["entity_type"]]) is not None:
                links.append((item[side], _TASK_LINK[item["entity_type"]]))
    exist = {r["id"] for r in conn.execute(
        "SELECT id FROM planner_tasks WHERE user_id = %s AND id = ANY(%s)",
        (user_id, [snap[link] for snap, link in links])).fetchall()}
    for snap, link in links:
        if snap[link] not in exist:
            snap[link] = None
    return items


def _label(snap):
    return (snap or {}).get("title") or ""


def plan_revert(conn, user_id, revision_id, direction="undo"):
    """Compute the 3-way plan for undo (after -> before) or restore (before -> after).

    Returns ``(revision, steps, conflicts)``; ``steps`` are items to change, ``conflicts`` need
    a user decision. Raises LookupError if not found.
    """
    rev = conn.execute(
        "SELECT * FROM ai_revisions WHERE id = %s AND user_id = %s", (revision_id, user_id)
    ).fetchone()
    if rev is None:
        raise LookupError("Revision not found")

    wanted_state = "applied" if direction == "undo" else "reverted"
    steps, conflicts = [], []
    for item in _items(conn, user_id, revision_id):
        if item["state"] != wanted_state:
            continue
        before, after = item["before"], item["after"]
        if item["action"] == "create":
            before = None
        base, target = (after, before) if direction == "undo" else (before, after)
        current = snapshot(conn, item["entity_type"], item["entity_id"], user_id)
        entry = {
            "item_id": item["id"],
            "entity_type": item["entity_type"],
            "entity_id": item["entity_id"],
            "action": item["action"],
            "title": _label(current) or _label(after) or _label(before),
            "target": target,
            "current": current,
        }
        if _matches(current, target):
            entry["noop"] = True
            steps.append(entry)
        elif _matches(current, base):
            steps.append(entry)
        else:
            entry["changed_fields"] = (_diff(current, base) if base
                                       else ["deleted" if current is None else "is_deleted"])
            ai_at, cur_at = item["entity_updated_at"], (current or {}).get("_updated_at")
            entry["ai_updated_at"] = ai_at
            entry["current_updated_at"] = cur_at
            entry["edited_after_ai"] = bool(ai_at and cur_at and cur_at > ai_at)
            conflicts.append(entry)
    return dict(rev), steps, conflicts


def public_conflict(c):
    def strip(s):
        return None if s is None else {k: v for k, v in s.items() if not k.startswith("_")}

    return to_jsonable({
        "item_id": c["item_id"],
        "entity_type": c["entity_type"],
        "entity_id": c["entity_id"],
        "title": c["title"],
        "changed_fields": c.get("changed_fields", []),
        "edited_after_ai": c.get("edited_after_ai", False),
        "current": strip(c["current"]),
        "target": strip(c["target"]),
        "options": [KEEP_MANUAL, OVERWRITE],
    })


def _write_target(conn, user_id, entity_type, entity_id, target):
    """Write ``target`` onto the entity. Returns True if a calendar push is needed."""
    table, fields = _TABLES[entity_type]
    current = snapshot(conn, entity_type, entity_id, user_id)
    if current is None:
        return False  # row was hard-deleted; nothing safe to restore onto

    if target is None:
        # Undo of a create: soft-delete (never hard-delete user-visible rows).
        conn.execute(
            f"UPDATE {table} SET is_deleted = 1, updated_at = CURRENT_TIMESTAMP "
            "WHERE id = %s AND user_id = %s",
            (entity_id, user_id),
        )
        return entity_type == "event" and reconcile_event(conn, user_id, entity_id, "delete")

    reviving = entity_type == "event" and current.get("is_deleted") and not target.get("is_deleted")
    if reviving:
        _revive_event(conn, user_id, entity_id)
    assignments = ", ".join(f"{f} = %s" for f in fields)
    conn.execute(
        f"UPDATE {table} SET {assignments}, updated_at = CURRENT_TIMESTAMP "
        "WHERE id = %s AND user_id = %s",
        (*[target.get(f) for f in fields], entity_id, user_id),
    )
    if entity_type != "event":
        return False
    op = "delete" if target.get("is_deleted") else ("create" if reviving else "update")
    return reconcile_event(conn, user_id, entity_id, op)


def revert(conn, user_id, revision_id, direction="undo", resolutions=None):
    """Undo or restore a revision atomically.

    ``resolutions`` maps ``item_id`` (int or str) to ``keep_manual`` or ``overwrite``. Raises
    :class:`ConflictError` (nothing written) if any conflict lacks a resolution. Caller commits
    and, if ``needs_push`` is true, calls ``calendar_engine.schedule_push``.
    """
    try:
        resolutions = {int(k): v for k, v in (resolutions or {}).items()}
    except (TypeError, ValueError):
        resolutions = {}
    for table, entity_type in (("planner_tasks", "task"), ("events", "event")):
        conn.execute(       # an edit that arrives between our check and our write has to wait
            f"""SELECT 1 FROM {table} WHERE user_id = %s AND id IN
                       (SELECT entity_id FROM ai_revision_items WHERE revision_id = %s AND entity_type = %s)
                 ORDER BY id FOR UPDATE""", (user_id, revision_id, entity_type))
    _rev, steps, conflicts = plan_revert(conn, user_id, revision_id, direction)

    unresolved = [c for c in conflicts if resolutions.get(c["item_id"]) not in (KEEP_MANUAL, OVERWRITE)]
    if unresolved:
        raise ConflictError([public_conflict(c) for c in unresolved])

    done_state = "reverted" if direction == "undo" else "applied"
    changed = kept = 0
    needs_push = False
    events = set()
    removed_tasks = []
    for step in steps:
        if not step.get("noop"):
            needs_push = _write_target(conn, user_id, step["entity_type"], step["entity_id"],
                                       step["target"]) or needs_push
            changed += 1
            if step["entity_type"] == "task" and _removes(step["target"]):
                removed_tasks.append(step["entity_id"])
        if step["entity_type"] == "event":
            events.add(step["entity_id"])
        conn.execute("UPDATE ai_revision_items SET state = %s WHERE id = %s", (done_state, step["item_id"]))
    for c in conflicts:
        if resolutions[c["item_id"]] == OVERWRITE:
            needs_push = _write_target(conn, user_id, c["entity_type"], c["entity_id"], c["target"]) or needs_push
            conn.execute("UPDATE ai_revision_items SET state = %s WHERE id = %s", (done_state, c["item_id"]))
            if c["entity_type"] == "event":
                events.add(c["entity_id"])
            if c["entity_type"] == "task" and _removes(c["target"]):
                removed_tasks.append(c["entity_id"])
            changed += 1
        else:
            conn.execute("UPDATE ai_revision_items SET state = 'kept_manual' WHERE id = %s", (c["item_id"],))
            kept += 1

    linked = 0
    if removed_tasks:
        cascaded, push = _cascade_study_blocks(conn, user_id, revision_id, removed_tasks, done_state)
        linked = len(cascaded)
        events.update(cascaded)
        needs_push = push or needs_push

    if direction == "undo":
        conn.execute(
            "UPDATE ai_revisions SET status = %s, reverted_at = %s WHERE id = %s",
            ("partially_undone" if kept else "undone", _utcnow(), revision_id),
        )
    else:
        conn.execute("UPDATE ai_revisions SET status = 'applied', reverted_at = NULL WHERE id = %s",
                     (revision_id,))
    pending = 0
    if events:
        pending = conn.execute(
            "SELECT COUNT(*) AS n FROM events WHERE user_id = %s AND id = ANY(%s) AND sync_status = 'pending'",
            (user_id, list(events)),
        ).fetchone()["n"]
    return {"revision_id": revision_id, "direction": direction, "changed": changed,
            "kept_manual": kept, "linked_blocks_removed": linked,
            "pending_calendar_sync": pending, "needs_push": needs_push}


def _removes(target):
    return target is None or bool(target.get("is_deleted"))


def _cascade_study_blocks(conn, user_id, revision_id, task_ids, state):
    """Soft-delete the future study blocks of tasks this revert removed, recording each as an
    is_cascade item left in ``state`` so the opposite revert revives it.
    Returns (event_ids, needs_push)."""
    now_utc = _utcnow().strftime("%Y-%m-%d %H:%M:%S")
    rows = conn.execute(
        """SELECT id FROM events
            WHERE user_id = %s AND is_deleted = 0 AND source = ANY(%s)
              AND planner_task_id = ANY(%s) AND start_time >= %s
            ORDER BY id FOR UPDATE""",
        (user_id, list(STUDY_BLOCK_SOURCES), list(task_ids), now_utc),
    ).fetchall()
    ids, needs_push = [], False
    for row in rows:
        live = snapshot(conn, "event", row["id"], user_id)
        conn.execute(
            "UPDATE events SET is_deleted = 1, updated_at = CURRENT_TIMESTAMP WHERE id = %s AND user_id = %s",
            (row["id"], user_id),
        )
        needs_push = reconcile_event(conn, user_id, row["id"], "delete") or needs_push
        gone = snapshot(conn, "event", row["id"], user_id)
        # The snapshot for the state we are leaving the item in is the deleted one: undo leaves
        # items 'reverted' (= before), restore leaves them 'applied' (= after).
        before, after = (gone, live) if state == "reverted" else (live, gone)
        conn.execute(
            """INSERT INTO ai_revision_items
                   (revision_id, entity_type, entity_id, action, before_snapshot, after_snapshot,
                    before_checksum, after_checksum, entity_updated_at, state, is_cascade)
               VALUES (%s, 'event', %s, 'update', %s, %s, %s, %s, %s, %s, TRUE)""",
            (revision_id, row["id"], jsonb(before), jsonb(after), checksum(before), checksum(after),
             gone.get("_updated_at"), state),
        )
        ids.append(row["id"])
    return ids, needs_push

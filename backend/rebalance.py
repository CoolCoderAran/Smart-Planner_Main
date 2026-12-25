"""Apply an MCTS schedule option to the database as one revision.

Only Syllabix study blocks (``events.source`` in STUDY_BLOCK_SOURCES) are ever created, moved
or soft-deleted here; the student's own calendar events are read only. Blocks are matched per
task so unchanged blocks are kept (minimal churn) and moved blocks reuse their event row, so a
block already synced to Google/Outlook/iCloud is PATCHed on the provider (through the
calendar_engine outbox) rather than deleted and re-created.

Staleness: the preview stores a fingerprint of the study blocks it planned around. Apply takes
the per-user schedule lock (db.lock_user_schedule) and recomputes it, so a block the student
moved by hand, or a second plan applied from another tab, makes this plan stale instead of
being silently overwritten or duplicated.
"""
from __future__ import annotations

from datetime import datetime, timezone
from itertools import zip_longest

import db
from calendar_engine import after_local_change
from revisions import RevisionRecorder
from scheduling_data import (STUDY_BLOCK_SOURCES, VISIBLE_EVENT_SQL, blocks_fingerprint, event_span,
                             study_blocks_since)
from timezones import user_zone, utc_text

NEW_BLOCK_SOURCE = "ai"   # this repo's source tag for AI-scheduled blocks


class StalePlanError(Exception):
    def __init__(self, message, details=None):
        super().__init__(message)
        self.details = details or []


def _busy_now(conn, user_id, lo, hi, tz):
    out = []
    for r in conn.execute(VISIBLE_EVENT_SQL, (user_id, lo, hi)).fetchall():
        if r["source"] in STUDY_BLOCK_SOURCES or r["hidden"]:
            continue
        span = event_span(r, tz)            # (a deadline from a calendar feed takes no time: it ends when it starts)
        if span and span[0] < span[1] and r["transparency"] != "transparent":
            out.append((*span, r["title"]))
    return out


def apply_option(conn, user_id, option, *, fingerprint=None, fingerprint_since=None, now=None,
                 kind="rebalance", verb="Rebalanced"):
    """Write ``option['blocks']`` as study blocks. Returns a summary dict.

    Raises StalePlanError if, since the preview: the study blocks changed (``fingerprint``
    over the blocks from ``fingerprint_since``), a block now overlaps a busy event or lies in
    the past, or a task is gone/completed. Caller commits, then calls
    calendar_engine.schedule_push when ``needs_push`` is set.
    """
    db.lock_user_schedule(conn, user_id)
    tz = user_zone(conn, user_id)
    now = now or datetime.now(timezone.utc)
    now_utc = utc_text(now)
    blocks = option.get("blocks") or []

    # ONE read of the movable blocks: the fingerprint check and the compare-and-set writes below
    # (see _guarded) must judge the same snapshot, or an edit landing between two reads would
    # become the baseline and be overwritten.
    checked = fingerprint is not None and fingerprint_since
    snapshot = study_blocks_since(conn, user_id, min(fingerprint_since, now_utc) if checked else now_utc)
    if checked and blocks_fingerprint([b for b in snapshot if b["start_time"] >= fingerprint_since]) != fingerprint:
        raise StalePlanError("Your study blocks changed since this plan was generated.")

    past = [b["title"] for b in blocks if b["start_utc"] < now_utc]
    if past:
        raise StalePlanError("Part of this plan is already in the past.", past)

    check_tasks(conn, user_id, blocks)

    if blocks:
        lo = min(b["start_utc"] for b in blocks)[:10]
        hi = max(b["end_utc"] for b in blocks)[:10] + " 23:59:59"
        busy = _busy_now(conn, user_id, lo, hi, tz)
        clashes = []
        for b in blocks:
            s, e = datetime.fromisoformat(b["start"]), datetime.fromisoformat(b["end"])
            for bs, be, title in busy:
                if s < be and bs < e:
                    clashes.append({"block": b["title"], "event": title, "start": b["start"]})
                    break
        if clashes:
            raise StalePlanError("Your calendar changed since this plan was generated.", clashes)

    existing = [b for b in snapshot if b["start_time"] >= now_utc]

    by_task_new, by_task_old = {}, {}
    for b in blocks:
        by_task_new.setdefault(int(b["task_id"]), []).append(b)
    for ev in existing:
        by_task_old.setdefault(ev["planner_task_id"], []).append(ev)

    kept, changes = 0, []            # as write_changes wants them, task by task
    for tid in sorted(set(by_task_new) | set(by_task_old)):
        new = list(by_task_new.get(tid, []))
        old = list(by_task_old.get(tid, []))
        # 1) exact matches stay untouched
        for b in list(new):
            match = next((o for o in old
                          if o["start_time"] == b["start_utc"] and o["end_time"] == b["end_utc"]), None)
            if match:
                old.remove(match)
                new.remove(b)
                kept += 1
        # 2) reuse the remaining old rows; 3) what is left over is surplus or missing
        changes += zip_longest(old, new)
    created, removed = sum(o is None for o, _b in changes), sum(b is None for _o, b in changes)
    moved = len(changes) - created - removed
    facts = [f"{n} {word}" for n, word in ((created, "new"), (moved, "moved"), (removed, "removed"), (kept, "unchanged")) if n]
    summary = f"{verb} ({option.get('label', 'plan')}): {', '.join(facts) if changes else 'everything stays where it is'}"
    return {"created": created, "moved": moved, "removed": removed, "kept": kept, "summary": summary,
            **write_changes(conn, user_id, changes, kind, summary)}


def check_tasks(conn, user_id, blocks):
    """Raises StalePlanError if the task of a planned block was completed or deleted in the meantime."""
    task_ids = sorted({int(b["task_id"]) for b in blocks})
    live = {
        r["id"] for r in conn.execute(
            """SELECT id FROM planner_tasks
                WHERE user_id = %s AND is_deleted = 0 AND completed = 0 AND id = ANY(%s)""",
            (user_id, task_ids),
        ).fetchall()
    } if task_ids else set()
    gone = [tid for tid in task_ids if tid not in live]
    if gone:
        raise StalePlanError("Some tasks changed since this plan was generated.", gone)


def write_changes(conn, user_id, changes, kind, summary):
    """Write study blocks as one revision with this ``summary``. ``changes``: (row on the calendar or None, new block or None).

    Returns the revision's id, None if there is nothing to change, and ``needs_push``. Raises StalePlanError if a row isn't as it
    was read any more. The caller holds the schedule lock, commits, and then calls calendar_engine.schedule_push if needed."""
    if not changes:
        return {"revision_id": None, "needs_push": False}
    moves = [(o, b) for o, b in changes if o and b]          # (remote copies get PATCHed)
    surplus = [o for o, b in changes if b is None]           # (remote copies get DELETEd)
    missing = [b for o, b in changes if o is None]

    recorder = RevisionRecorder(conn, user_id, kind, summary)
    before = recorder.capture("event", [o["id"] for o, _b in changes if o])
    _guarded(conn, """UPDATE events SET start_time = %s, end_time = %s, title = %s,
                             updated_at = CURRENT_TIMESTAMP
                       WHERE id = %s AND user_id = %s""",
             [((b["start_utc"], b["end_utc"], _title(b), o["id"], user_id), o) for o, b in moves])
    _guarded(conn, "UPDATE events SET is_deleted = 1, updated_at = CURRENT_TIMESTAMP "
                   "WHERE id = %s AND user_id = %s", [((o["id"], user_id), o) for o in surplus])
    new_ids = add_blocks(conn, user_id, missing)
    queued = [after_local_change(conn, user_id, [o["id"] for o, _b in moves] + new_ids, "update"),
              after_local_change(conn, user_id, [o["id"] for o in surplus], "delete")]

    unrecorded = iter(new_ids)
    for o, b in changes:
        if o is None:
            recorder.created("event", next(unrecorded))
        elif b is None:
            recorder.deleted("event", o["id"], before[o["id"]])
        else:
            recorder.updated("event", o["id"], before[o["id"]])

    return {"revision_id": recorder.finish(), "needs_push": any(queued)}


def add_blocks(conn, user_id, blocks):
    """Write study blocks and return their ids. A block for a sample task is sample data like the task: it is cleared
    together with it and never sent to a connected calendar."""
    return [row["id"] for row in db.each(
        conn,
        """INSERT INTO events
               (user_id, planner_task_id, title, description, location, category,
                start_time, end_time, is_all_day, source, transparency, is_sample)
           VALUES (%s, %s, %s, %s, '', 'AI Schedule', %s, %s, 0, %s, 'opaque',
                   EXISTS (SELECT 1 FROM planner_tasks WHERE id = %s AND is_sample))
           RETURNING id""",
        [(user_id, int(b["task_id"]), _title(b), "Scheduled by Syllabix Intelligence",
          b["start_utc"], b["end_utc"], NEW_BLOCK_SOURCE, int(b["task_id"])) for b in blocks])]


def _guarded(conn, sql, changes):
    """Run an UPDATE for each of ``changes`` (its parameters, the existing study block), only if the row is still
    exactly what the plan was checked against. The fingerprint check above runs before any write, and manual calendar
    edits don't take the schedule lock, so a student's drag can commit in between; this compare-
    and-set (re-evaluated by PostgreSQL after it waits on the row lock) turns that race into a
    StalePlanError instead of silently overwriting the student's change."""
    done = db.each(
        conn, sql + """ AND is_deleted = 0 AND title = %s AND start_time = %s AND end_time = %s
                        AND updated_at IS NOT DISTINCT FROM %s RETURNING id""",
        [(*params, seen["title"], seen["start_time"], seen["end_time"], seen["updated_at"]) for params, seen in changes])
    stale = [seen["title"] for (_params, seen), row in zip(changes, done) if row is None]
    if stale:
        raise StalePlanError("A study block changed while this plan was being applied.", stale)


def _title(block):
    if "name" in block:                             # it is on the calendar already and stays what it is
        return block["name"]
    if block.get("kind") == "review":
        return str(block["title"])[:255]
    suffix = f" ({block['chunk_index']}/{block['chunk_count']})" if block.get("chunk_count", 1) > 1 else ""
    return f"Study: {block['title']}{suffix}"[:255]

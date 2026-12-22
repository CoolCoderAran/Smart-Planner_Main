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

import db
from revisions import RevisionRecorder, reconcile_event
from scheduling_data import (STUDY_BLOCK_SOURCES, VISIBLE_EVENT_SQL, blocks_fingerprint, parse_event_time,
                             study_blocks_since, user_tz, utc_text)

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
        if (r["transparency"] or "opaque") == "transparent":
            continue
        try:
            s = parse_event_time(r["start_time"], r["is_all_day"], tz)
            e = parse_event_time(r["end_time"], r["is_all_day"], tz)
        except ValueError:
            continue
        if s and e:
            out.append((s, e, r["title"]))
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
    tz = user_tz(conn, user_id)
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

    label = option.get("label", "plan")
    recorder = RevisionRecorder(conn, user_id, kind, f"{verb} schedule ({label})")
    user = conn.execute("SELECT username FROM users WHERE id = %s", (user_id,)).fetchone()
    username = user["username"] if user else None

    by_task_new, by_task_old = {}, {}
    for b in blocks:
        by_task_new.setdefault(int(b["task_id"]), []).append(b)
    for ev in existing:
        by_task_old.setdefault(ev["planner_task_id"], []).append(ev)

    kept = moved = created = removed = 0
    needs_push = False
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
        # 2) reuse remaining old rows by moving them (remote copy gets PATCHed)
        for b, o in zip(list(new), list(old)):
            before = recorder.capture("event", o["id"])
            _guarded(conn, """UPDATE events SET start_time = %s, end_time = %s, title = %s,
                                     updated_at = CURRENT_TIMESTAMP
                               WHERE id = %s AND user_id = %s""",
                     (b["start_utc"], b["end_utc"], _title(b), o["id"], user_id), o)
            needs_push = reconcile_event(conn, user_id, o["id"], "update") or needs_push
            recorder.updated("event", o["id"], before)
            new.remove(b)
            old.remove(o)
            moved += 1
        # 3) leftovers: soft-delete surplus blocks (remote copy gets DELETEd), create missing ones
        for o in old:
            before = recorder.capture("event", o["id"])
            _guarded(conn, "UPDATE events SET is_deleted = 1, updated_at = CURRENT_TIMESTAMP "
                           "WHERE id = %s AND user_id = %s", (o["id"], user_id), o)
            needs_push = reconcile_event(conn, user_id, o["id"], "delete") or needs_push
            recorder.deleted("event", o["id"], before)
            removed += 1
        for b in new:
            event_id = conn.execute(
                """INSERT INTO events
                       (user_id, username, planner_task_id, title, description, location, category,
                        start_time, end_time, is_all_day, source, transparency)
                   VALUES (%s, %s, %s, %s, %s, '', 'AI Schedule', %s, %s, 0, %s, 'opaque')
                   RETURNING id""",
                (user_id, username, tid, _title(b), "Scheduled by Syllabix Intelligence",
                 b["start_utc"], b["end_utc"], NEW_BLOCK_SOURCE),
            ).fetchone()["id"]
            needs_push = reconcile_event(conn, user_id, event_id, "create") or needs_push
            recorder.created("event", event_id)
            created += 1

    summary = f"{verb} ({label}): {created} new, {moved} moved, {removed} removed, {kept} kept"
    if created or moved or removed:
        recorder.finish(summary)
    else:
        recorder.discard()      # plan identical to the calendar: nothing to undo
    return {"revision_id": recorder.revision_id, "created": created, "moved": moved,
            "removed": removed, "kept": kept, "summary": summary, "needs_push": needs_push}


def _guarded(conn, sql, params, seen):
    """Run an UPDATE of one existing study block only if the row is still exactly what the plan
    was checked against. The fingerprint check above runs before any write, and manual calendar
    edits don't take the schedule lock, so a student's drag can commit in between; this compare-
    and-set (re-evaluated by PostgreSQL after it waits on the row lock) turns that race into a
    StalePlanError instead of silently overwriting the student's change."""
    cur = conn.execute(
        sql + """ AND is_deleted = 0 AND title = %s AND start_time = %s AND end_time = %s
                  AND updated_at IS NOT DISTINCT FROM %s""",
        (*params, seen["title"], seen["start_time"], seen["end_time"], seen["updated_at"]),
    )
    if cur.rowcount != 1:
        raise StalePlanError("A study block changed while this plan was being applied.", [seen["title"]])


def _title(block):
    if block.get("kind") == "review":
        return str(block["title"])[:255]
    suffix = f" ({block['chunk_index']}/{block['chunk_count']})" if block.get("chunk_count", 1) > 1 else ""
    return f"Study: {block['title']}{suffix}"[:255]

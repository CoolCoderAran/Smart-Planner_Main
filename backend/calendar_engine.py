"""Calendar sync engine: provider-agnostic orchestration, conflict rules and the outbox.

Providers (backend/calendar_providers) only talk to remote services. This module owns every
database write and every rule about WHEN something moves, so the invariants live in one place.

INVARIANTS (each is covered by tests/integration/calendar/)
  1. Pulls never mark anything pending. Only a student's own edit does (after_local_change).
     That is what makes an infinite push<->pull ping-pong impossible.
  2. An incoming change whose etag equals the one we already hold is our own push echoing back
     (or no change at all) and is ignored.
  3. Conflict rule = last-write-wins on modification time, with a visible badge:
     both sides changed -> the newer change wins; if the remote one wins the event is flagged
     sync_status='conflict' with a note so the student can see their edit was replaced.
  4. is_sample rows NEVER leave Syllabix: they are never queued, pushed, or exported.
  5. Local deletes become tombstones (is_deleted + deleted_at) that are pushed as remote DELETEs,
     and a tombstoned event is never resurrected by a later pull.
  6. Failures are classified and recorded (sync_history + connection.last_error, redacted),
     never swallowed. A dead credential flips the connection to needs_reauth; transient errors
     leave the work queued for the next attempt.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from psycopg import errors as pg_errors

import db
import secret_box
from calendar_providers import PROVIDER_LABELS, get_provider
from calendar_providers import ics as ics_module
from calendar_providers.base import (Connection, ProviderError, RemoteConflict, RemoteEvent,
                                     RemoteGone, Window, naive_utc, sanitize_error, utc_str)

logger = logging.getLogger("syllabix.calendar")

STALE_AFTER = timedelta(minutes=5)       # opportunistic sync threshold
HISTORY_KEEP = 40
PUSH_BATCH = 100
MAX_LINKS = 20                           # subscribed .ics links per student
MANUAL_SYNC_SECONDS = 30                 # after this the rest goes on in the background
BACKGROUND_SYNCS = 4                     # at a time; each keeps one of the 10 database connections
FEED_PAST_DAYS = 120
COMPARE_FIELDS = ("title", "description", "location", "start_time", "end_time", "is_all_day", "transparency")
LOCAL_ORIGIN_SOURCES = ("calendar", "ai")     # events Syllabix itself created


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def _iso(dt):
    return dt.isoformat() + "Z" if dt else None


def _zone(conn, user_id):
    row = conn.execute("SELECT timezone FROM users WHERE id = %s", (user_id,)).fetchone()
    try:
        return ZoneInfo(row["timezone"] if row and row["timezone"] else "UTC")
    except ZoneInfoNotFoundError:
        return timezone.utc


# ===========================================================================
# connections
# ===========================================================================

def provider_availability():
    """What the UI may offer, and the setup hint for anything that needs server config."""
    from calendar_providers import google, microsoft
    return [
        {"id": "google", "label": PROVIDER_LABELS["google"], "kind": "oauth",
         "configured": google.configured(),
         "setup_hint": "" if google.configured() else "Google sync isn't set up on this server (GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET)."},
        {"id": "microsoft", "label": PROVIDER_LABELS["microsoft"], "kind": "oauth",
         "configured": microsoft.configured(),
         "setup_hint": "" if microsoft.configured() else microsoft.SETUP_HINT},
        {"id": "apple", "label": PROVIDER_LABELS["apple"], "kind": "password", "configured": True, "setup_hint": ""},
        {"id": "ics", "label": PROVIDER_LABELS["ics"], "kind": "file", "configured": True, "setup_hint": ""},
    ]


def _public(row, counts=None):
    """A connection as the browser may see it. NEVER includes tokens, passwords or URLs."""
    counts = counts or {}
    return {
        "id": row["id"], "provider": row["provider"],
        "provider_label": PROVIDER_LABELS.get(row["provider"], row["provider"]),
        "name": row["display_name"] or PROVIDER_LABELS.get(row["provider"], row["provider"]),
        "account": row["account_label"], "visible": bool(row["is_visible"]),
        "is_default_target": bool(row["is_default_target"]), "can_write": bool(row["can_write"]),
        "status": row["status"], "needs_reauth": row["status"] == "needs_reauth",
        "last_synced_at": _iso(row["last_synced_at"]), "last_error": row["last_error"],
        "event_count": counts.get(row["id"], {}).get("events", 0),
        "pending_count": counts.get(row["id"], {}).get("pending", 0),
    }


def list_connections(conn, user_id):
    adopt_legacy_google(conn, user_id)
    rows = conn.execute("SELECT * FROM calendar_connections WHERE user_id = %s ORDER BY id", (user_id,)).fetchall()
    counts = {}
    for r in conn.execute(
        """SELECT connection_id, COUNT(*) FILTER (WHERE is_deleted = 0) AS events,
                  COUNT(*) FILTER (WHERE sync_status IN ('pending', 'error')) AS pending
             FROM events WHERE user_id = %s AND connection_id IS NOT NULL GROUP BY connection_id""", (user_id,)
    ).fetchall():
        counts[r["connection_id"]] = {"events": r["events"], "pending": r["pending"]}
    return [_public(r, counts) for r in rows]


def load_connection(conn, user_id, connection_id):
    """(row, Connection) with credentials decrypted for ONE operation, or (None, None)."""
    row = conn.execute("SELECT * FROM calendar_connections WHERE id = %s AND user_id = %s",
                       (connection_id, user_id)).fetchone()
    if row is None:
        return None, None
    credentials = {}
    if row["credentials_enc"]:
        try:
            credentials = json.loads(secret_box.decrypt(row["credentials_enc"]) or "{}")
        except ValueError:
            credentials = {}

    def save_tokens(access, refresh, expiry, scope):
        conn.execute(
            """UPDATE calendar_connections
                  SET access_token_enc = %s, refresh_token_enc = %s, token_expiry = %s,
                      granted_scope = %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s""",
            (secret_box.encrypt(access), secret_box.encrypt(refresh), expiry, scope or "", connection_id))
        conn.commit()          # a refreshed token must survive even if the rest of the sync fails

    c = Connection(
        id=row["id"], user_id=user_id, provider=row["provider"],
        external_calendar_id=row["external_calendar_id"], can_write=bool(row["can_write"]),
        access_token=secret_box.decrypt(row["access_token_enc"]),
        refresh_token=secret_box.decrypt(row["refresh_token_enc"]),
        token_expiry=row["token_expiry"], granted_scope=row["granted_scope"] or "",
        credentials=credentials, source_url=secret_box.decrypt(row["source_url_enc"]),
        sync_token=row["sync_token"], user_tz=_zone(conn, user_id), save_tokens=save_tokens)
    return row, c


def create_connection(conn, user_id, provider, external_calendar_id, *, display_name="", account_label="",
                      access_token=None, refresh_token=None, expires_in=None, scope="", credentials=None,
                      source_url=None, can_write=False):
    """Insert or refresh a connection (credentials encrypted). Returns its id. The first
    writable connection becomes the default target for new events."""
    expiry = naive_utc(datetime.now(timezone.utc) + timedelta(seconds=int(expires_in))) if expires_in else None
    row = conn.execute(
        """INSERT INTO calendar_connections
               (user_id, provider, external_calendar_id, display_name, account_label, access_token_enc,
                refresh_token_enc, token_expiry, granted_scope, credentials_enc, source_url_enc, can_write)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
           ON CONFLICT (user_id, provider, external_calendar_id) DO UPDATE SET
               display_name = COALESCE(NULLIF(EXCLUDED.display_name, ''), calendar_connections.display_name),
               account_label = COALESCE(NULLIF(EXCLUDED.account_label, ''), calendar_connections.account_label),
               access_token_enc = COALESCE(EXCLUDED.access_token_enc, calendar_connections.access_token_enc),
               refresh_token_enc = COALESCE(EXCLUDED.refresh_token_enc, calendar_connections.refresh_token_enc),
               token_expiry = EXCLUDED.token_expiry, granted_scope = EXCLUDED.granted_scope,
               credentials_enc = COALESCE(EXCLUDED.credentials_enc, calendar_connections.credentials_enc),
               source_url_enc = COALESCE(EXCLUDED.source_url_enc, calendar_connections.source_url_enc),
               can_write = EXCLUDED.can_write, status = 'connected', last_error = NULL,
               sync_token = NULL, updated_at = CURRENT_TIMESTAMP
           RETURNING id""",
        (user_id, provider, external_calendar_id, display_name[:200], account_label[:200],
         secret_box.encrypt(access_token), secret_box.encrypt(refresh_token), expiry, scope or "",
         secret_box.encrypt(json.dumps(credentials)) if credentials else None,
         secret_box.encrypt(source_url), can_write)).fetchone()
    if can_write:
        conn.execute(
            """UPDATE calendar_connections SET is_default_target = TRUE
                WHERE id = %s AND NOT EXISTS (SELECT 1 FROM calendar_connections
                                               WHERE user_id = %s AND is_default_target)""",
            (row["id"], user_id))
    conn.commit()
    return row["id"]


def set_visibility(conn, user_id, connection_id, visible):
    n = conn.execute("UPDATE calendar_connections SET is_visible = %s, updated_at = CURRENT_TIMESTAMP "
                     "WHERE id = %s AND user_id = %s", (bool(visible), connection_id, user_id)).rowcount
    conn.commit()
    return n > 0


def set_default_target(conn, user_id, connection_id):
    """Choose where NEW events go (a writable connection), or None for 'Syllabix only'."""
    conn.execute("UPDATE calendar_connections SET is_default_target = FALSE WHERE user_id = %s", (user_id,))
    if connection_id is not None:
        n = conn.execute("UPDATE calendar_connections SET is_default_target = TRUE "
                         "WHERE id = %s AND user_id = %s AND can_write", (connection_id, user_id)).rowcount
        if n == 0:
            conn.rollback()
            return False
    conn.commit()
    return True


def delete_connection(conn, user_id, connection_id, keep_events=False):
    """Disconnect. This NEVER deletes anything on the provider: imported events are either
    hidden here (default) or kept as detached local copies, and are excluded from any future push."""
    row = conn.execute("SELECT id, provider FROM calendar_connections WHERE id = %s AND user_id = %s",
                       (connection_id, user_id)).fetchone()
    if row is None:
        return False
    now = _now()
    if not keep_events:
        conn.execute("UPDATE events SET is_deleted = 1, deleted_at = %s WHERE connection_id = %s AND is_deleted = 0",
                     (now, connection_id))
    conn.execute("""UPDATE events SET provider = 'detached', connection_id = NULL, external_id = NULL,
                           etag = NULL, sync_status = 'local' WHERE connection_id = %s""", (connection_id,))
    conn.execute("DELETE FROM calendar_connections WHERE id = %s", (connection_id,))
    if row["provider"] == "google":
        conn.execute("DELETE FROM google_calendar_accounts WHERE user_id = %s", (user_id,))
    conn.commit()
    return True


def adopt_legacy_google(conn, user_id):
    """One-time, idempotent import of the pre-MegaCycle single-account Google connection (plain
    tokens in google_calendar_accounts) into an encrypted calendar_connections row, plus a
    backfill of sync columns for events that were already linked to Google."""
    legacy = conn.execute(
        """SELECT g.* FROM google_calendar_accounts g
            WHERE g.user_id = %s AND NOT EXISTS
                  (SELECT 1 FROM calendar_connections c WHERE c.user_id = g.user_id AND c.provider = 'google')""",
        (user_id,)).fetchone()
    if legacy is None:
        return None
    from calendar_providers import google
    expiry = legacy["token_expiry"]
    row = conn.execute(
        """INSERT INTO calendar_connections
               (user_id, provider, external_calendar_id, display_name, access_token_enc, refresh_token_enc,
                token_expiry, granted_scope, can_write, is_default_target, last_synced_at)
           VALUES (%s, 'google', %s, 'Google Calendar', %s, %s, %s, %s, TRUE,
                   NOT EXISTS (SELECT 1 FROM calendar_connections WHERE user_id = %s AND is_default_target), %s)
           ON CONFLICT (user_id, provider, external_calendar_id) DO NOTHING RETURNING id""",
        (user_id, legacy["google_calendar_id"] or "primary", secret_box.encrypt(legacy["access_token"]),
         secret_box.encrypt(legacy["refresh_token"]), expiry, google.SCOPES, user_id, legacy["last_synced_at"])).fetchone()
    if row:
        conn.execute(
            """UPDATE events SET provider = 'google', connection_id = %s, external_id = google_event_id,
                      sync_status = 'synced' WHERE user_id = %s AND google_event_id IS NOT NULL AND connection_id IS NULL""",
            (row["id"], user_id))
    conn.commit()
    return row["id"] if row else None


# ===========================================================================
# history + connection state
# ===========================================================================

def _begin_history(conn, user_id, provider, connection_id, trigger):
    hid = conn.execute("INSERT INTO sync_history (user_id, connection_id, provider, trigger) VALUES (%s, %s, %s, %s) RETURNING id",
                       (user_id, connection_id, provider, trigger)).fetchone()["id"]
    conn.commit()
    return hid


def _finish_history(conn, user_id, hid, status, stats, error, started):
    conn.execute(
        """UPDATE sync_history SET finished_at = CURRENT_TIMESTAMP, status = %s, pulled = %s, pushed = %s,
                  deleted = %s, conflicts = %s, error = %s, duration_ms = %s WHERE id = %s""",
        (status, stats["pulled"], stats["pushed"], stats["deleted"], stats["conflicts"],
         (error or None) and sanitize_error(error), int((time.monotonic() - started) * 1000), hid))
    conn.execute(
        """DELETE FROM sync_history WHERE user_id = %s AND id NOT IN
               (SELECT id FROM sync_history WHERE user_id = %s ORDER BY started_at DESC, id DESC LIMIT %s)""",
        (user_id, user_id, HISTORY_KEEP))
    conn.commit()


def _mark_connection(conn, connection_id, *, ok, error=None, needs_reauth=False, sync_token=None,
                     set_token=False, can_write=None):
    if ok:
        conn.execute(
            """UPDATE calendar_connections SET status = 'connected', last_synced_at = %s, last_error = NULL,
                      last_error_at = NULL, sync_token = CASE WHEN %s THEN %s ELSE sync_token END,
                      updated_at = CURRENT_TIMESTAMP WHERE id = %s""",
            (_now(), set_token, sync_token, connection_id))
    else:
        conn.execute(
            """UPDATE calendar_connections SET status = %s, last_error = %s, last_error_at = %s,
                      can_write = COALESCE(%s, can_write), updated_at = CURRENT_TIMESTAMP WHERE id = %s""",
            ("needs_reauth" if needs_reauth else "error", sanitize_error(error), _now(), can_write, connection_id))
    conn.commit()


def _new_stats():
    return {"pulled": 0, "pushed": 0, "deleted": 0, "conflicts": 0}


# ===========================================================================
# pull: apply remote changes (the conflict rules)
# ===========================================================================

def _create_google_task(conn, user_id, remote, tz):
    """Existing behaviour, preserved: a new Google event also becomes one planner task."""
    due_date, due_time, minutes = None, None, 30
    if remote.is_all_day:
        due_date = remote.start_time[:10] or None
    else:
        start = datetime.strptime(remote.start_time[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        end = datetime.strptime(remote.end_time[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        local = start.astimezone(tz)
        due_date, due_time = local.strftime("%Y-%m-%d"), local.strftime("%H:%M")
        minutes = min(max(int((end - start).total_seconds() // 60), 1), 1440)
    return conn.execute(
        """INSERT INTO planner_tasks (user_id, parent_id, title, notes, due_date, due_time, estimated_minutes,
                                      subject, priority, completed, is_deleted)
           VALUES (%s, NULL, %s, %s, %s, %s, %s, 'Google Calendar', 2, 0, 0) RETURNING id""",
        (user_id, remote.title, remote.description[:5000], due_date, due_time, minutes)).fetchone()["id"]


def _soft_delete_remote(conn, ex, remote, now, provider_label):
    conflict = ex["sync_status"] in ("pending", "error") and not ex["deleted_at"]
    note = f"Deleted on {provider_label}; your unsynced edit was discarded." if conflict else None
    conn.execute(
        """UPDATE events SET is_deleted = 1, deleted_at = %s, sync_status = 'synced', etag = %s,
                  last_synced_at = %s, conflict_note = %s, updated_at = %s WHERE id = %s""",
        (now, remote.etag, now, note, now, ex["id"]))
    return conflict


def apply_remote(conn, user_id, c_row, remote: RemoteEvent, now, tz):
    """Apply ONE remote event. Returns 'created' | 'updated' | 'unchanged' | 'deleted' | 'conflict'.

    Never sets sync_status='pending' (invariant 1)."""
    provider = c_row["provider"]
    label = PROVIDER_LABELS.get(provider, provider)
    ex = conn.execute("SELECT * FROM events WHERE connection_id = %s AND external_id = %s",
                      (c_row["id"], remote.external_id)).fetchone()

    if remote.deleted:
        if ex is None or ex["is_deleted"]:
            return "unchanged"
        return "conflict" if _soft_delete_remote(conn, ex, remote, now, label) else "deleted"

    if ex is None:
        task_id = _create_google_task(conn, user_id, remote, tz) if provider == "google" else None
        row = conn.execute(
            """INSERT INTO events (user_id, planner_task_id, title, description, location, category, start_time,
                                   end_time, is_all_day, source, google_event_id, provider, connection_id,
                                   external_id, etag, sync_status, last_synced_at, remote_modified_at, is_sample,
                                   transparency)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'synced', %s, %s, FALSE, %s)
               ON CONFLICT (connection_id, external_id)
                   WHERE connection_id IS NOT NULL AND external_id IS NOT NULL DO NOTHING
               RETURNING id""",
            (user_id, task_id, remote.title or "(No title)", remote.description, remote.location,
             remote.category, remote.start_time, remote.end_time, remote.is_all_day, provider,
             remote.external_id if provider == "google" else None, provider, c_row["id"], remote.external_id,
             remote.etag, now, remote.modified_at, remote.transparency)).fetchone()
        if row is not None:
            return "created"
        ex = conn.execute("SELECT * FROM events WHERE connection_id = %s AND external_id = %s",
                          (c_row["id"], remote.external_id)).fetchone()    # lost a race: fall through

    if ex["is_deleted"]:
        return "unchanged"                      # tombstone: never resurrect (invariant 5)

    if remote.etag and ex["etag"] == remote.etag and ex["transparency"] == remote.transparency:
        return "unchanged"                      # echo of our own push / nothing changed (invariant 2)
    # (A free/busy mismatch under the same etag is a row synced before transparency was
    # imported: fall through so the next full listing backfills it.)

    if all(ex[f] == getattr(remote, f) for f in COMPARE_FIELDS):
        conn.execute("UPDATE events SET etag = %s, remote_modified_at = %s, last_synced_at = %s WHERE id = %s",
                     (remote.etag, remote.modified_at, now, ex["id"]))
        return "unchanged"

    if ex["sync_status"] in ("pending", "error"):
        # Both sides changed since the last sync: last-write-wins (invariant 3).
        local_ts = ex["local_modified_at"] or ex["updated_at"]
        if remote.modified_at is None or (local_ts and local_ts >= remote.modified_at):
            conn.execute(                      # keep ours; adopt the remote etag so our push passes If-Match
                """UPDATE events SET etag = %s, remote_modified_at = %s, last_synced_at = %s,
                          conflict_note = %s WHERE id = %s""",
                (remote.etag, remote.modified_at, now, f"Changed on {label} too; your newer edit was kept.", ex["id"]))
            return "conflict"
        conn.execute(
            """UPDATE events SET title = %s, description = %s, location = %s, start_time = %s, end_time = %s,
                      is_all_day = %s, transparency = %s, etag = %s, remote_modified_at = %s, last_synced_at = %s,
                      sync_status = 'conflict', sync_error = NULL, conflict_note = %s, updated_at = %s
                WHERE id = %s""",
            (remote.title, remote.description, remote.location, remote.start_time, remote.end_time,
             remote.is_all_day, remote.transparency, remote.etag, remote.modified_at, now,
             f"A newer change on {label} replaced your unsynced edit.", now, ex["id"]))
        return "conflict"

    conn.execute(
        """UPDATE events SET title = %s, description = %s, location = %s, start_time = %s, end_time = %s,
                  is_all_day = %s, transparency = %s, etag = %s, remote_modified_at = %s, last_synced_at = %s,
                  sync_status = 'synced', sync_error = NULL, conflict_note = NULL, updated_at = %s WHERE id = %s""",
        (remote.title or "(No title)", remote.description, remote.location, remote.start_time, remote.end_time,
         remote.is_all_day, remote.transparency, remote.etag, remote.modified_at, now, now, ex["id"]))
    return "updated"


def _apply_pull(conn, user_id, c_row, c, result, window, stats):
    now, tz = _now(), c.user_tz
    for remote in result.events:
        outcome = apply_remote(conn, user_id, c_row, remote, now, tz)
        if outcome in ("created", "updated"):
            stats["pulled"] += 1
        elif outcome == "deleted":
            stats["deleted"] += 1
        elif outcome == "conflict":
            stats["conflicts"] += 1
    if result.full:
        present = {r.external_id for r in result.events if not r.deleted}
        stale = conn.execute(
            """SELECT id, external_id FROM events
                WHERE connection_id = %s AND is_deleted = 0 AND sync_status IN ('synced', 'conflict')
                  AND start_time >= %s AND start_time < %s""",
            (c_row["id"], utc_str(window.start), utc_str(window.end))).fetchall()
        missing = [r["id"] for r in stale if r["external_id"] not in present]
        # A feed that suddenly returns nothing is more likely broken than deliberately emptied.
        if missing and not (not present and len(stale) >= 5 and c_row["provider"] in ("ics", "apple")):
            conn.execute("UPDATE events SET is_deleted = 1, deleted_at = %s, last_synced_at = %s, updated_at = %s "
                         "WHERE id = ANY(%s)", (now, now, now, missing))
            stats["deleted"] += len(missing)
    conn.commit()


# ===========================================================================
# push: the outbox
# ===========================================================================

def _is_read_only(ev, c_row) -> bool:
    return (not c_row["can_write"]) or c_row["provider"] == "ics" or (
        c_row["provider"] == "apple" and "#" in (ev.get("external_id") or ""))


def after_local_change(conn, user_id, event_id, op):
    """Call INSIDE the request's transaction, right after a local create/update/delete, then
    commit and call schedule_push(). Marks the event for outbound sync. Returns True if work
    was queued. Sample events are never queued (invariant 4)."""
    ev = conn.execute("SELECT id, is_sample, provider, connection_id, external_id FROM events "
                      "WHERE id = %s AND user_id = %s", (event_id, user_id)).fetchone()
    if ev is None:
        return False
    now = _now()
    if ev["is_sample"]:
        conn.execute("UPDATE events SET local_modified_at = %s WHERE id = %s", (now, event_id))
        return False
    target = None
    if ev["connection_id"]:
        target = conn.execute("SELECT id FROM calendar_connections WHERE id = %s AND user_id = %s AND can_write "
                              "AND provider <> 'ics'", (ev["connection_id"], user_id)).fetchone()
    elif ev["provider"] == "local":
        target = conn.execute("SELECT id FROM calendar_connections WHERE user_id = %s AND is_default_target "
                              "AND can_write", (user_id,)).fetchone()
    if op == "delete":
        if ev["external_id"] and target:
            conn.execute("UPDATE events SET sync_status = 'pending', local_modified_at = %s, deleted_at = %s, "
                         "sync_error = NULL WHERE id = %s", (now, now, event_id))
            return True
        conn.execute("UPDATE events SET deleted_at = %s, local_modified_at = %s WHERE id = %s", (now, now, event_id))
        return False
    if target:
        conn.execute("UPDATE events SET sync_status = 'pending', local_modified_at = %s, sync_error = NULL, "
                     "conflict_note = NULL WHERE id = %s", (now, event_id))
        return True
    conn.execute("UPDATE events SET local_modified_at = %s WHERE id = %s", (now, event_id))
    return False


def _synced(conn, ev_id, res, provider, c_id, now, note=None):
    conn.execute(
        """UPDATE events SET provider = %s, connection_id = %s, external_id = %s, etag = %s,
                  remote_modified_at = %s, sync_status = 'synced', last_synced_at = %s, sync_error = NULL,
                  conflict_note = COALESCE(%s, conflict_note),
                  google_event_id = CASE WHEN %s = 'google' THEN %s ELSE google_event_id END
            WHERE id = %s""",
        (provider, c_id, res.external_id, res.etag, res.modified_at, now, note, provider, res.external_id, ev_id))


def _link_created(conn, ev_id, res, provider_name, connection_id, now):
    """Write a freshly created remote id back onto the local event. If a concurrent pull already
    imported that very remote event as a separate row, the unique index rejects the write-back;
    that imported copy IS this event, so drop it and link ours (never leave a duplicate)."""
    try:
        with conn.transaction():
            _synced(conn, ev_id, res, provider_name, connection_id, now)
    except pg_errors.UniqueViolation:
        conn.execute("DELETE FROM events WHERE connection_id = %s AND external_id = %s AND id <> %s",
                     (connection_id, res.external_id, ev_id))
        _synced(conn, ev_id, res, provider_name, connection_id, now)


def _resolve_push_conflict(conn, provider, c_row, c, ev, now, stats):
    """The remote copy changed since our etag. Last-write-wins on modification time."""
    label = PROVIDER_LABELS.get(c_row["provider"], c_row["provider"])
    remote = provider.fetch(c, ev["external_id"])
    stats["conflicts"] += 1
    if remote is None or remote.deleted:
        conn.execute("UPDATE events SET is_deleted = 1, deleted_at = %s, sync_status = 'synced', "
                     "conflict_note = %s WHERE id = %s",
                     (now, f"Deleted on {label}; your edit was discarded.", ev["id"]))
        return
    local_ts = ev["local_modified_at"] or ev["updated_at"]
    if remote.modified_at is None or (local_ts and local_ts >= remote.modified_at):
        res = provider.push_update(c, {**ev, "etag": remote.etag})        # retry once with the fresh etag
        _synced(conn, ev["id"], res, c_row["provider"], c_row["id"], now,
                f"Changed on {label} too; your newer edit was kept.")
        stats["pushed"] += 1
    else:
        conn.execute(
            """UPDATE events SET title = %s, description = %s, location = %s, start_time = %s, end_time = %s,
                      is_all_day = %s, transparency = %s, etag = %s, remote_modified_at = %s, last_synced_at = %s,
                      sync_status = 'conflict', sync_error = NULL, conflict_note = %s, updated_at = %s WHERE id = %s""",
            (remote.title, remote.description, remote.location, remote.start_time, remote.end_time,
             remote.is_all_day, remote.transparency, remote.etag, remote.modified_at, now,
             f"A newer change on {label} replaced your unsynced edit.", now, ev["id"]))


def push_pending(conn, user_id, only_connection_id=None, trigger="push"):
    """Push queued local changes. Returns {connection_id: stats}. Sample rows are excluded in
    the query AND re-checked per event (defence in depth)."""
    default = conn.execute("SELECT id FROM calendar_connections WHERE user_id = %s AND is_default_target AND can_write",
                           (user_id,)).fetchone()
    rows = conn.execute(
        """SELECT * FROM events WHERE user_id = %s AND NOT is_sample AND sync_status IN ('pending', 'error')
            ORDER BY local_modified_at NULLS FIRST, id LIMIT %s""", (user_id, PUSH_BATCH)).fetchall()
    by_conn = {}
    for ev in rows:
        target_id = ev["connection_id"] or (default["id"] if default else None)
        if target_id and (only_connection_id is None or target_id == only_connection_id):
            by_conn.setdefault(target_id, []).append(dict(ev))
    results = {}
    for target_id, events in by_conn.items():
        c_row, c = load_connection(conn, user_id, target_id)
        if c_row is None or c_row["status"] == "needs_reauth" or not c_row["can_write"]:
            continue
        provider = get_provider(c_row["provider"])
        stats, error, started, reauth = _new_stats(), None, time.monotonic(), False
        hid = _begin_history(conn, user_id, c_row["provider"], target_id, trigger)
        for ev in events:
            if ev.get("is_sample"):
                raise AssertionError("sample event reached the outbound path")    # invariant 4
            now = _now()
            try:
                if ev["is_deleted"]:
                    if ev["external_id"]:
                        provider.push_delete(c, ev)
                        conn.execute("UPDATE events SET sync_status = 'synced', last_synced_at = %s, sync_error = NULL "
                                     "WHERE id = %s", (now, ev["id"]))
                        stats["deleted"] += 1
                    else:
                        conn.execute("UPDATE events SET sync_status = 'local' WHERE id = %s", (ev["id"],))
                elif not ev["external_id"]:
                    _link_created(conn, ev["id"], provider.push_create(c, ev), c_row["provider"], target_id, now)
                    stats["pushed"] += 1
                elif _is_read_only(ev, c_row):
                    conn.execute("UPDATE events SET sync_status = 'local', conflict_note = %s WHERE id = %s",
                                 ("Edits to this event stay on Syllabix.", ev["id"]))
                else:
                    _synced(conn, ev["id"], provider.push_update(c, ev), c_row["provider"], target_id, now)
                    stats["pushed"] += 1
                conn.commit()
            except RemoteConflict:
                conn.rollback()
                try:
                    _resolve_push_conflict(conn, provider, c_row, c, ev, now, stats)
                    conn.commit()
                except ProviderError as exc:
                    conn.rollback()
                    error = exc.message
                    conn.execute("UPDATE events SET sync_error = %s WHERE id = %s", (sanitize_error(exc.message), ev["id"]))
                    conn.commit()
            except RemoteGone:
                conn.rollback()
                stats["conflicts"] += 1
                conn.execute("UPDATE events SET is_deleted = 1, deleted_at = %s, sync_status = 'synced', conflict_note = %s "
                             "WHERE id = %s", (now, "Deleted on the provider; your edit was discarded.", ev["id"]))
                conn.commit()
            except ProviderError as exc:
                conn.rollback()
                error = exc.message
                new_status = "pending" if exc.retryable else "error"
                conn.execute("UPDATE events SET sync_status = %s, sync_error = %s WHERE id = %s",
                             (new_status, sanitize_error(exc.message), ev["id"]))
                conn.commit()
                if exc.needs_reauth:
                    reauth = True
                    _mark_connection(conn, target_id, ok=False, error=exc.message, needs_reauth=True,
                                     can_write=False if exc.code == "scope" else None)
                    break
                if exc.retryable:
                    break                                   # don't hammer a struggling service
            except Exception:  # noqa: BLE001 - one bad row must not stop the rest of the batch
                conn.rollback()
                logger.exception("Unexpected failure pushing event %s", ev["id"])
                error = "Something unexpected went wrong while syncing an event."
                conn.execute("UPDATE events SET sync_status = 'error', sync_error = %s WHERE id = %s", (error, ev["id"]))
                conn.commit()
        status = "ok" if not error else ("partial" if (stats["pushed"] or stats["deleted"]) else "error")
        if stats["pushed"] or stats["deleted"] or stats["conflicts"] or error:
            _finish_history(conn, user_id, hid, status, stats, error, started)
        else:
            conn.execute("DELETE FROM sync_history WHERE id = %s", (hid,))
            conn.commit()
        if error and status == "error" and not reauth:
            _mark_connection(conn, target_id, ok=False, error=error)
        results[target_id] = stats
    return results


# ===========================================================================
# sync orchestration
# ===========================================================================

def _queue_backfill(conn, user_id, c_row):
    """Manual Sync Now: also export existing local events (never samples) to the default target."""
    if not c_row["is_default_target"]:
        return
    window = Window.default()
    conn.execute(
        """UPDATE events SET sync_status = 'pending', local_modified_at = COALESCE(local_modified_at, %s)
            WHERE user_id = %s AND NOT is_sample AND is_deleted = 0 AND provider = 'local'
              AND connection_id IS NULL AND sync_status = 'local' AND source = ANY(%s)
              AND start_time >= %s""",
        (_now(), user_id, list(LOCAL_ORIGIN_SOURCES), utc_str(window.start)))
    conn.commit()


def sync_connection(conn, user_id, connection_id, trigger="manual"):
    """Pull then push for one connection. Never raises for provider failures: they are recorded
    (history + connection state) and reflected in the returned summary."""
    c_row, c = load_connection(conn, user_id, connection_id)
    if c_row is None:
        raise LookupError("connection not found")
    provider = get_provider(c_row["provider"])
    hid = _begin_history(conn, user_id, c_row["provider"], connection_id, trigger)
    stats, started, error, status, needs_reauth, can_write = _new_stats(), time.monotonic(), None, "ok", False, None
    window = Window.default()
    try:
        result = provider.pull(c, window)
        _apply_pull(conn, user_id, c_row, c, result, window, stats)
        _mark_connection(conn, connection_id, ok=True, sync_token=result.next_sync_token,
                         set_token=result.next_sync_token is not None)
        if provider.supports_push and c_row["can_write"]:
            if trigger == "manual":
                _queue_backfill(conn, user_id, c_row)
            pushed = push_pending(conn, user_id, only_connection_id=connection_id, trigger=trigger).get(connection_id)
            if pushed:
                for key in ("pushed", "deleted", "conflicts"):
                    stats[key] += pushed[key]
    except ProviderError as exc:
        conn.rollback()
        status, error, needs_reauth = "error", exc.message, exc.needs_reauth
        can_write = False if exc.code == "scope" else None
        _mark_connection(conn, connection_id, ok=False, error=exc.message, needs_reauth=exc.needs_reauth, can_write=can_write)
    except Exception:  # noqa: BLE001 - recorded, not swallowed
        conn.rollback()
        logger.exception("Unexpected calendar sync failure (connection %s)", connection_id)
        status, error = "error", "Something unexpected went wrong while syncing."
        _mark_connection(conn, connection_id, ok=False, error=error)
    _finish_history(conn, user_id, hid, status, stats, error, started)
    return {"connection_id": connection_id, "provider": c_row["provider"], "status": status, "error": error,
            "needs_reauth": needs_reauth, **stats}


def sync_all(conn, user_id, trigger="manual"):
    adopt_legacy_google(conn, user_id)
    ids = [r["id"] for r in conn.execute(
        "SELECT id FROM calendar_connections WHERE user_id = %s ORDER BY id", (user_id,)).fetchall()]
    until, results = time.monotonic() + MANUAL_SYNC_SECONDS, []
    while ids and time.monotonic() < until:
        results.append(sync_connection(conn, user_id, ids.pop(0), trigger))
    sync_in_background(user_id, ids)
    return results


# ===========================================================================
# background execution (non-blocking outbound + opportunistic refresh)
# ===========================================================================

_state_lock = threading.Lock()
_running, _dirty, _threads, _last_auto = set(), set(), [], {}
_waiting_students = set()
_background = threading.BoundedSemaphore(BACKGROUND_SYNCS)


class AlreadySyncing(ProviderError):
    def __init__(self):
        super().__init__("Your calendars are syncing already. Give it a moment.", "busy")


@contextlib.contextmanager
def syncing(user_id):
    """Around a sync that the student waits for. One at a time: until somebody else's server has
    answered, it keeps a request thread and a database connection."""
    with _state_lock:
        if user_id in _waiting_students:
            raise AlreadySyncing
        _waiting_students.add(user_id)
    try:
        yield
    finally:
        with _state_lock:
            _waiting_students.discard(user_id)


def _spawn(target, *args):
    if os.environ.get("CALENDAR_SYNC_INLINE") == "1":          # deterministic for tests
        target(*args)
        return
    thread = threading.Thread(target=target, args=args, daemon=True, name="calendar-sync")
    with _state_lock:
        _threads[:] = [t for t in _threads if t.is_alive()] + [thread]
    thread.start()


def wait_for_pending(timeout=10.0):
    deadline = time.monotonic() + timeout
    for thread in list(_threads):
        thread.join(max(0.0, deadline - time.monotonic()))


def _push_worker(user_id):
    """Drain this student's outbox. A second request arriving mid-run just marks the student
    dirty and the running worker loops again; no two workers push for one student at once."""
    with _state_lock:
        if user_id in _running:
            _dirty.add(user_id)
            return
        _running.add(user_id)
    try:
        while True:
            try:
                with _background, db.get_pool().connection() as conn:
                    push_pending(conn, user_id, trigger="push")
            except Exception:  # noqa: BLE001
                logger.exception("Background calendar push failed (user %s)", user_id)
            with _state_lock:
                if user_id in _dirty:
                    _dirty.discard(user_id)
                    continue
                _running.discard(user_id)
                return
    finally:
        with _state_lock:
            _running.discard(user_id)


def schedule_push(user_id):
    """Fire-and-forget outbound sync. Safe to call after every local change; the durable
    sync_status='pending' marker means a lost thread is retried on the next sync."""
    _spawn(_push_worker, user_id)


def _auto_sync_worker(user_id, connection_ids):
    for cid in connection_ids:
        try:
            with _background, db.get_pool().connection() as conn:
                sync_connection(conn, user_id, cid, "auto")
        except Exception:  # noqa: BLE001
            logger.exception("Background calendar refresh failed (connection %s)", cid)


def opportunistic_sync(conn, user_id):
    """Refresh stale connections in the background when the student opens the calendar.
    Returns the connection ids queued (usually empty)."""
    now = time.monotonic()
    with _state_lock:
        for student in [u for u, at in _last_auto.items() if now - at >= 60]:
            del _last_auto[student]
        if user_id in _last_auto:
            return []
        _last_auto[user_id] = now
    cutoff = _now() - STALE_AFTER
    ids = [r["id"] for r in conn.execute(
        """SELECT id FROM calendar_connections WHERE user_id = %s AND status = 'connected'
              AND (last_synced_at IS NULL OR last_synced_at < %s)""", (user_id, cutoff)).fetchall()]
    if ids:
        _spawn(_auto_sync_worker, user_id, ids)
    return ids


# ===========================================================================
# .ics import
# ===========================================================================

def _ics_connection(conn, user_id, key, name, source_url=None):
    return create_connection(conn, user_id, "ics", key, display_name=name, source_url=source_url, can_write=False)


def import_ics_text(conn, user_id, text, name="Imported .ics"):
    """One-off import of an uploaded/pasted .ics. De-duplicates by UID: re-importing the same
    file (or an updated export) updates in place and never creates duplicates."""
    tz = _zone(conn, user_id)
    now = datetime.now(timezone.utc)
    events, skipped = ics_module.parse_ics(text, tz, Window(now - timedelta(days=365), now + timedelta(days=730)))
    c_id = _ics_connection(conn, user_id, "upload", name)
    c_row = conn.execute("SELECT * FROM calendar_connections WHERE id = %s", (c_id,)).fetchone()
    counts = {"created": 0, "updated": 0, "unchanged": 0, "removed": 0}
    stamp = _now()
    for remote in events:
        outcome = apply_remote(conn, user_id, c_row, remote, stamp, tz)
        counts[{"created": "created", "updated": "updated", "deleted": "removed"}.get(outcome, "unchanged")] += 1
    conn.commit()
    return {"connection_id": c_id, "total": len(events), "skipped": skipped, **counts}


def subscribe_ics_url(conn, user_id, url, name=None):
    """Live subscription: the URL is validated (public hosts only), stored encrypted, and
    refreshed on every sync."""
    url = ics_module.validate_public_url(url)
    key = hashlib.sha256(url.encode()).hexdigest()[:16]
    links = conn.execute("SELECT external_calendar_id AS key FROM calendar_connections "
                         "WHERE user_id = %s AND source_url_enc IS NOT NULL", (user_id,)).fetchall()
    if len(links) >= MAX_LINKS and key not in {r["key"] for r in links}:
        raise ProviderError(f"You can follow up to {MAX_LINKS} calendar links. Remove one first.", "too_many")
    c_id = _ics_connection(conn, user_id, key, (name or "Calendar subscription")[:200], source_url=url)
    return sync_connection(conn, user_id, c_id, "manual")


# ===========================================================================
# private feed
# ===========================================================================

def _feed_row(conn, user_id):
    return conn.execute("SELECT * FROM calendar_feeds WHERE user_id = %s", (user_id,)).fetchone()


def ensure_feed_token(conn, user_id):
    row = _feed_row(conn, user_id)
    token = secret_box.decrypt(row["token_enc"]) if row else None
    if token:
        return token
    return rotate_feed_token(conn, user_id)


def rotate_feed_token(conn, user_id):
    """New private URL; the old one stops working immediately."""
    token = secrets.token_urlsafe(32)
    conn.execute(
        """INSERT INTO calendar_feeds (user_id, token_hash, token_enc) VALUES (%s, %s, %s)
           ON CONFLICT (user_id) DO UPDATE SET token_hash = EXCLUDED.token_hash, token_enc = EXCLUDED.token_enc,
                  rotated_at = CURRENT_TIMESTAMP, last_accessed_at = NULL""",
        (user_id, secret_box.digest(token), secret_box.encrypt(token)))
    conn.commit()
    return token


def user_for_feed_token(conn, token):
    row = conn.execute("SELECT user_id, last_accessed_at FROM calendar_feeds WHERE token_hash = %s",
                       (secret_box.digest(token or ""),)).fetchone()
    if row is None:
        return None
    if not row["last_accessed_at"] or row["last_accessed_at"] < _now() - timedelta(minutes=5):
        conn.execute("UPDATE calendar_feeds SET last_accessed_at = %s WHERE user_id = %s", (_now(), row["user_id"]))
        conn.commit()
    return row["user_id"]


def feed_events(conn, user_id):
    """Events Syllabix itself owns: local-origin only (imports already live in the student's
    other calendars, and exporting them back would duplicate), never samples, never deleted."""
    cutoff = utc_str(datetime.now(timezone.utc) - timedelta(days=FEED_PAST_DAYS))
    return [dict(r) for r in conn.execute(
        """SELECT id, title, description, location, category, start_time, end_time, is_all_day, updated_at
             FROM events WHERE user_id = %s AND is_deleted = 0 AND NOT is_sample AND source = ANY(%s)
              AND start_time >= %s ORDER BY start_time, id""",
        (user_id, list(LOCAL_ORIGIN_SOURCES), cutoff)).fetchall()]


def sync_in_background(user_id, connection_ids):
    """Run a first/refresh sync off the request thread (used right after connecting)."""
    if connection_ids:
        _spawn(_auto_sync_worker, user_id, list(connection_ids))



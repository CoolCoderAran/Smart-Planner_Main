# MegaCycle 1: unified multi-provider calendar sync + dashboard-grade /calendar

Auth, Mail, Onboarding/Tour and the four theme token sets are unchanged.

## Part 1: why imports worked but exports never pushed (audit)

| # | Root cause (all confirmed in code) | Fix |
|---|---|---|
| 1 | `/events/add|update|delete` had **no Google awareness**. Push lived only inside the manual `POST /google/sync`, and only for *creates* (`google_event_id IS NULL`). Edits and deletes could never propagate. | An **outbox**: every local create/update/delete marks the row `pending` in the same transaction, then a non-blocking background push runs after commit. Updates use `If-Match`; deletes leave a tombstone. |
| 2 | The push loop did `if status not in (200, 201): continue`, so **every failure was silent** and the UI reported "Exported: 0" as success. | Errors are classified (`retryable` / `needs_reauth` / permanent), stored redacted in `sync_history`, shown in the UI, and the change stays queued. |
| 3 | The OAuth callback **never checked which scopes were granted**. Under Google's granular consent a student can untick "edit", which silently turns every export into a 403. | The granted scope is stored; read-only grants set `can_write = FALSE`, show a "Reconnect with edit access" banner, and a 403 flips the connection to `needs_reauth` with an actionable message. |
| 4 | Tokens were refreshed only *before* a sync, not on a 401; `invalid_grant` was swallowed. | Silent refresh-on-401 + one retry; refreshed tokens are persisted; a dead refresh token asks the student to reconnect. |
| 5 | Pull re-listed a fixed window every time, **overwrote local edits unconditionally**, and could never see deletes. | `syncToken` incremental pulls, **410 Gone → automatic full resync** (and reconciliation of events that vanished), cancelled/deleted items handled. |
| 6 | `events` had no etag / status / tombstone columns. | New columns + `calendar_connections` + `sync_history` (lock-free migration, same pattern as Cycle 4). |

**Conflict rule (no ping-pong):** pulls never mark anything pending, an incoming etag equal to ours is our own push echoing back and is ignored, and when both sides changed the **newer modification wins** (last-write-wins) with a visible **Conflict** badge and note on the event. Remote deletion beats an unsynced edit (noted). Verified: three consecutive syncs after a push write nothing.

## Part 2: provider layer (`backend/calendar_providers/`, `backend/calendar_engine.py`)
- **Google**: hardened two-way sync (above). Same routes and redirect URI as before.
- **Microsoft Graph**: OAuth + PKCE, delta queries, full resync on expired delta, push. Disabled with a setup hint naming `MS_CLIENT_ID` / `MS_CLIENT_SECRET` when unset.
- **Apple iCloud (CalDAV)**: app-specific password form; discovery, `calendar-query`, conditional PUT/DELETE; GET-modify-PUT preserves properties we don't manage; redirects off `*.icloud.com` refused. Edits to one occurrence of a recurring event stay local rather than corrupting the series.
- **.ics (no keys)**: upload, paste or URL; **de-duplicated by UID** (re-import updates in place; DB-level unique index); RRULEs expanded; one malformed VEVENT no longer rejects a whole feed; optional live subscription; SSRF-guarded fetch (no private/loopback/metadata addresses, no credentials in URLs, 5 MB cap, redirects re-validated).
- **Private feed**: `/calendar/feed/<token>.ics` (read-only, hash-indexed token, regenerate kills the old URL immediately, ETag/304, `no-referrer`/`noindex`) and a 1-click `/calendar/export.ics`. Only SmartPlanner-originated events are exported (imports would duplicate in the student's other calendars).
- **Where new events go**: the first writable connection becomes the default target; the student can switch to "SmartPlanner only" or another calendar. Disconnecting never deletes anything on the provider.

## Part 3: /calendar (same craft as the Cycle 3 workspace)
Left rail (calendars with provider dots, visibility switches, `Synced 2m ago` / `Error` / `Not connected`, Sync now) · Day / Week / Month / Agenda · overlap lanes · click or drag to create · inline editor (events and tasks) · keyboard shortcuts (T, ←/→, D/W/M/A, N, Esc) · right drawer with **PostgreSQL-computed** stats (hours this week vs last, busiest day, overlap count, free focus windows, next-72h load, sync health log) and connect/feed controls. Provider colours are derived from existing theme tokens; `calendar.css` has zero literal colours. Time is always the student's saved timezone (DST-tested), never the browser's.

## Guardrails
- **Secrets**: OAuth tokens, Apple passwords and private subscription URLs are Fernet-encrypted (`CALENDAR_ENCRYPTION_KEY`, rotation supported), never returned by any API, never logged; provider error text is redacted before storage. Tests scan every JSON response, `sync_history`, `last_error` and log output.
- **Samples never leave**: `is_sample` rows are rejected at four layers (queueing, outbox query, a per-event assertion, feed export). Imports are always `is_sample = FALSE`.
- All write endpoints enforce CSRF; imports/connects are rate limited.

## Bugs found and fixed along the way
1. **A latent Cycle 3 deadlock.** `ensure_auth_schema()` ran `ALTER TABLE users` on a second connection *while rendering the verify banner*, i.e. while the request held a lock on `users`. A freshly started worker whose first request was a logged-in page view would hang. It now has the lock-free fast path, a `lock_timeout`, and runs before the request opens its connection. Regression: `tests/mc1_migration_lock.py`.
2. Write-back race: a pull importing an event between our create and its write-back would hit the unique index and kill the push batch. It now links the existing row and isolates per-event failures.
3. `needs_reauth` was being overwritten by the generic error handler, and the conflict note by the follow-up push (both caught by tests).

## Setup you must do
1. `pip install -r requirements.txt` (new: cryptography, icalendar, recurring-ical-events, defusedxml; pinned to releases ≥ 14 days old).
2. Set `CALENDAR_ENCRYPTION_KEY` (see `.env.example`).
3. Google: no change (same redirect URI). Existing connections are adopted and **re-encrypted automatically** on first use; the old plaintext `google_calendar_accounts` rows are left in place and unused (drop them after you're satisfied).
4. Outlook (optional): Azure app registration + `MS_CLIENT_ID` / `MS_CLIENT_SECRET`, redirect `<APP_BASE_URL>/api/calendar/microsoft/callback`.
5. `build.sh` now also fails the deploy if any new file is missing.

## Verification (real PostgreSQL)
`tests/run_megacycle1.sh`: google 42 · microsoft 18 · apple 21 · ics 38 · routes 70 · migration-lock 6 · /calendar UI (jsdom) 96. Re-run green: Cycle 3 (55 + 64 + 32 browser), Cycle 4 (125 + 6 + 48 browser), pre-existing `mail_engine_smoke` 88 and `auth_email_smoke` 85.

## Not verified: read this
- **No live provider accounts.** Google, Microsoft and iCloud were exercised against faithful *fakes of each protocol* (bearer auth, If-Match/412, syncToken/410, delta/@removed, PROPFIND/REPORT/conditional PUT). Test against a real account for each before relying on it, especially iCloud discovery and Graph's `If-Match` on event PATCH (conflicts are handled by LWW either way).
- **Google's first listing** uses `timeMin/timeMax` + `syncToken`; Google documents the token as valid for that request shape, but it's the first thing to check if incremental pulls ever look empty.
- **No real browser**: layout/visual polish of the new page is unverified (jsdom has no layout engine). Eyeball it in each theme and at phone width.
- The `.ics` URL guard resolves DNS then connects (a DNS-rebinding window remains theoretically); IP-literal and private-resolution cases are blocked.
- Outbound push runs on daemon threads; a worker restart mid-push is covered by the durable `pending` marker (retried on the next sync or Sync now), not lost.
- First **Sync now** on an existing install exports old local events (not samples) to the default calendar, as the old sync did. Say if you'd rather make that opt-in.
- Calendar-imported Google events still create a planner task each (preserved existing behaviour). Outlook/iCloud/.ics imports do not.

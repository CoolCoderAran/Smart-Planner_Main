# Cycle 3: what changed

## Part 1: debugging and auth/mail hardening

**Root causes found (all reproduced before fixing)**

| Symptom | Cause | Fix |
|---|---|---|
| `/about` returned 500 | Code loads `partials/site_header.html`; the file sat in `templates/` | Restored `templates/partials/` |
| **No email was ever sent** (verification, reset, welcome) | `email_service` renders `email/<name>.html` + `.txt`; the folder didn't exist, `base.html`/`_macros.html` were missing, no `.txt` twins. The error was swallowed, so signups looked fine | Restored `templates/email/`; added `_macros.html` and three `.txt` templates |
| `/reset-password/<valid token>` returned 500 | `password_meter` macro missing from `auth_macros.html` | Added `password_meter` + `success_callout`; signup now uses the shared meter |
| Login "Forgot password?" went to `/contact` | Wrong href | Points to `/forgot-password` |
| Navbar logo 404 | `static/logo.svg` missing | Added |
| Stale `static/tailwind.config.js` served publicly, unused by the build | Duplicate | Removed |

**Google Sign-In** (`/auth/google`, `/auth/google/callback` in `backend/app.py`, separate from Calendar connect)
- Authorization-code flow with PKCE (S256), `state` and `nonce`; ID token checked for issuer, audience, expiry, nonce, `email_verified`.
- `google_signin_url` is passed to `/login` and `/signup`; the button is hidden if `GOOGLE_CLIENT_ID/SECRET` are unset.
- **Pre-hijack guard:** an *unverified* email/password account is never merged. The person is sent back to `/login` with an inline message asking them to verify first. Verified or new accounts sign in with `email_verified = TRUE`. A different Google account can't take over an already-linked email.
- New columns (added lazily, idempotent): `users.google_sub` (unique), `users.password_set`. Google-created accounts have an unguessable placeholder password and `password_set = FALSE`; the emailed reset link lets them add one.
- **You must register** `<APP_BASE_URL>/auth/google/callback` as an authorized redirect URI on the Google OAuth client.

**Privacy:** deleting an account calls `resend.Contacts.remove(email=…, audience_id=…)` on a background thread, exception-safe. Google-only accounts can delete with just typing DELETE.

**Mail:** Resend calls were already on daemon threads; the real bug was the missing templates. Verified a 1.2 s Resend send does not slow signup. Reset tokens: signed, 1 h, single-use.

## Part 2: workspace and themes

- **Themes:** Calm Obsidian (default), Modern Light, Glassmorphism, Midnight Cyber. Nordic Forest removed; users who had it saved are migrated to Obsidian. All four define one semantic contract (`--bg-canvas/surface/elevated`, `--border-hairline`, `--text-primary/secondary`, `--accent-primary/soft`, plus status tokens); old variable names are aliased from it, so Planner/Calendar/Focus/Analytics/AI re-skin automatically. Every text pairing is >= 4.5:1.
- **Pre-paint boot** (`theme-boot.js`) + server-rendered `data-theme` = no flash. Switcher pill persists to `localStorage` and the account (`/api/settings`).
- **Workspace:** full-viewport three-pane layout: collapsible rail, Adaptive Schedule canvas (7-day tabs, positioned timeline, overlap lanes, tasks), Terra inspector drawer. Rail becomes an off-canvas drawer < 900 px; inspector is an overlay < 1280 px.
- **Placeholders wired as hooks:** dictation bar (`window.SmartPlannerDictation`, assign a `provider`), Rebalance Week (`sp:rebalance-week` event), wearable connect (`sp:terra-connect`). 72 h deadline pressure and focus velocity are real, computed from your tables (`backend/dashboard_data.py`, read-only).
- **Verification banner:** slim, dismissible, theme-aware; resend is limited to 1 per 60 s server-side.
- `tailwind.config.js` scans all new templates and exposes theme-aware `ws-*` colours. `build.sh` now fails the deploy if a required template/asset is missing.

## Tests (run against real PostgreSQL)
`tests/part1_smoke.py` (55) · `tests/part2_dashboard.py` (64) · existing `backend/mail_engine_smoke.py` (88) and `backend/auth_email_smoke.py` (85, needs its documented pre-migration DB).

## Known gaps
- `static/audio/{pink,brown,rain,cafe,fire,beta}.mp3` are referenced by the Study page but not in the repo. I can't supply real recordings; the page degrades silently and `build.sh` warns.
- Not seen in a real browser: this environment has no browser. Layout was verified by rendering real data, running the real JS in jsdom, and contrast-checking tokens. Eyeball it once in each theme.
- `mail_engine_smoke.py` isn't re-runnable on the same DB (fixed signup address); it needs an initialised, clean database.

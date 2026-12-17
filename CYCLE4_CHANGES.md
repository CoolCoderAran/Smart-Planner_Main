# Cycle 4: onboarding walk-in, sample week, Driver.js tour, live Terra context

Cycle 3's three-pane layout, the four theme token sets, and all Auth / Mail / Google / task / Pomodoro routes are unchanged. Everything below is additive.

## Part 1: one-question walk-in
- New `users` columns, applied lazily and idempotently: `onboarding_completed BOOLEAN NOT NULL DEFAULT FALSE`, `study_mode TEXT` (CHECK: `finals_crunch | daily_flow | balanced`), `has_sample_data BOOLEAN NOT NULL DEFAULT FALSE`.
- **Existing accounts are marked `onboarding_completed = TRUE` the first time the migration runs.** Otherwise every current student would get the modal and a sample week dumped on top of their real data. Only accounts created afterwards start at FALSE.
- Dashboard shows a theme-aware modal (focus-trapped, `inert` workspace, keyboard accessible): *"What's your focus right now?"* with the three cards from the brief. Clicking a card calls `POST /api/onboarding/complete`, which saves the mode, seeds the sample week, and the page reloads straight into the tour.
- Additions beyond the brief (small, say if you'd rather not have them): a **"Skip for now"** link (completes with no sample data and no tour, so nobody is trapped), and **"Change focus"** in the Terra drawer, which reopens the dialog to recalibrate (updates the mode only; no reseed).
- Seeding failure never traps a student: the answer is committed first; a seed error is logged and the response says `seeded: false`.

## Part 2: sample seeder (`backend/sample_seeder.py`)
- `seed_sample_week(user_id, study_mode)` and `clear_sample_data(user_id)`: atomic, optional `conn=`, row-locked (double-clicks can't seed twice).
- Marker: `is_sample BOOLEAN` on `planner_tasks`, `events`, `focus_sessions` (+ tiny partial indexes).
- A week per mode: ~10 tasks (one overdue, a few completed), ~30 events (classes, study/focus blocks, one deliberate overlap so the canvas shows side-by-side blocks on **any** weekday), and 14 days of focus sessions (so velocity and its trend look alive).
- **Clearing deletes only `is_sample` rows.** Edge cases handled and tested: a real subtask a student hung under a sample task is promoted to top-level first (otherwise `ON DELETE CASCADE` would delete it); real focus sessions/events that point at a sample task survive (their link is just nulled); other users' samples are untouched.
- `POST /api/onboarding/clear-sample` + a slim dismissible hairline banner with **"Clear sample data & start fresh"** whenever `has_sample_data` is true. The flag self-heals if the student deletes every sample row by hand.
- **Achievements ignore sample rows**, so seeded sessions can never earn permanent badges. The dashboard streak and analytics *do* include them, deliberately, so the sample week looks alive.

## Part 3: Driver.js tour
- Driver.js **1.14.0** (MIT, published 33 days ago) vendored unmodified in `static/vendor/driver/` with its licence; no CDN.
- `static/tour.css` skins it entirely with the semantic tokens (`--bg-elevated`, `--border-hairline`, `--text-primary`, `--accent-primary`, plus `--border-strong`, `--accent-soft`, `--on-accent`, `--shadow-pop`). It contains zero literal colours, so all four themes work without per-theme code.
- Steps: Dictation Bar → Adaptive Schedule Canvas → Terra Context drawer (opens the drawer, restores the student's layout afterwards). The last step has **Keep exploring** and, while sample data exists, **Clear sample data & start fresh**. Replay with the **?** button in the header.
- Copy is deliberately honest: voice capture and Rebalance Week are described as arriving later, because those are still Cycle 3 placeholders.

## Part 4: `build_terra_context(user_id)` -> AI endpoint
- `backend/terra_context.py`: read-only; reuses `dashboard_data` so the AI and the dashboard can't disagree. Returns a structured dict plus a compact `prompt` block: study mode, tasks due in 72 h (title, course, priority, due timestamp, status), overdue backlog + top items, focus velocity, remaining scheduled hours in the next 7 days, and whether sample data is active.
- Injected into the system prompt in `ai.py` (section "5. LIVE CONTEXT"). Zero-task users get an explicit empty-state block ("don't invent data"). If building the context fails, chat still answers without it.
- Student-written titles are flattened, capped and JSON-quoted, and the block says to treat them as data, never instructions (prompt-injection hardening; tested).
- **Missing `OPENAI_API_KEY` now returns a clean `503 AI_NOT_CONFIGURED`** instead of a generic 500, and no longer consumes the student's rate-limit quota.
- The Terra drawer gets a small rule-based **Pacing advice** block from the same context (no API call).

## Bugs found and fixed while verifying
1. **Migration self-deadlock (mine, caught by the tests).** The lazy `ALTER TABLE` ran on a second connection while the request's own connection held a lock, so the first dashboard load after a deploy would have hung. Fix: a lock-free `information_schema` fast path (the steady state never issues an `ALTER`), a `lock_timeout`, and a `before_request` hook that migrates *before* the request opens its DB connection. `tests/part4_migration_lock.py` reproduces the original hang in a fresh process.
2. A network failure during onboarding showed the browser's raw "Failed to fetch"; it now shows a friendly message.
3. The seeded overlap demo silently disappeared for weekend sign-ups; it's now anchored to the first weekday.

## Verification (real PostgreSQL; 503 checks)
`tests/part4_onboarding.py` 125 · `tests/part4_migration_lock.py` 6 · `tests/browser/onboarding_tour.test.js` 48 (jsdom + the real Driver.js) · Cycle 3 suites 55 + 64 + 32 · pre-existing `mail_engine_smoke` 88 and `auth_email_smoke` 85. Browser tests need `npm i --no-save jsdom` and `python tests/browser/dump_pages.py` first.

## Not verified / worth a look
- **No real browser here.** jsdom has no layout engine, so Driver.js popover *placement* and the modal's visual polish are unverified. Eyeball the tour and modal once in each theme, especially step 2 (the schedule is a tall element) and step 3 on a narrow screen.
- Terra now also sends study mode, focus metrics and event counts to OpenAI (task titles were already sent). Worth a glance at the privacy policy wording.
- Seeded rows are real rows, so they appear in `/planner`, `/calendar` and data exports until cleared (their notes say "Sample data").

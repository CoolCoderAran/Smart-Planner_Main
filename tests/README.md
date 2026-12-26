# Syllabix test suite

One entry point for everything: `pytest`.

```
tests/
  conftest.py          shared fixtures: fresh PostgreSQL per session, migrated app, signed-in clients,
                       row factories, fake OpenAI / Resend, sample rules, scheduler configs, crunch weeks
  smoke.py             a cold start of the real containers (needs Docker only; not part of pytest)
  support/             test doubles + helpers (imported, never collected)
  fixtures/            planner_nlp_cases.json (shared by the Python parser and its JavaScript twin)
  unit/                pure logic, no database (Lisp sandbox, MCTS, DAG, telemetry, FSRS, NLP, AI payloads ...), one word for
                       one thing in every visible text (test_wording.py), what the pages load (test_static_contract.py)
  property/            Hypothesis property-based + fuzz tests (scheduler/rescue/energy invariants, parsers, Lisp, engines)
  integration/         real Flask + PostgreSQL: every API, migrations, security matrix, calendar sync, edge cases,
                       time zones (clock changes, "Asia/Calcutta"), the same answer on every page (test_pages_agree.py),
                       legal pages against the code (test_public_pages.py), parts of a page that fail (test_degraded.py) and
                       everything that can go wrong between two calendars (calendar/test_sync_trouble.py)
  e2e/                 headless Chromium (Playwright): a student's journey, the first visit with the sample semester,
                       a day planned by energy, a password reset, the welcome steps with /docs and the ? window, theme
                       matrix, stored XSS, the guest demo (into it from the landing and the login page, its banner in
                       every theme, out again), the pages before the login at three sizes,
                       accessibility (audit.js: contrast, focus rings, touch, layout at three sizes); jsdom browser-logic suites
```

## Running

```bash
pip install -r requirements-dev.txt          # pytest, hypothesis, pytest-cov, pytest-xdist
npm ci && npm ci --prefix tests/e2e          # tailwind (built CSS) + jsdom for the page tests
```

```bash
pytest -n 4                                  # everything, in four processes: ~4,400 tests in ~3 min
pytest                                       # the same, one after the other: ~9 min
pytest -m unit                               # pure logic, seconds, no database
pytest -m "unit or property"                 # + property tests
pytest -m integration                        # needs PostgreSQL
pytest -m e2e                                # needs node + Playwright Chromium
pytest --cov --cov-report=term-missing       # coverage of backend/ (see .coveragerc)
HYPOTHESIS_PROFILE=ci pytest -m property     # 200 examples per property instead of 60 (same ones every run)
HYPOTHESIS_PROFILE=explore pytest -m property  # 500 fresh random examples: hunt for new failures
```

With `-n 4` the tests of a file stay together in one process. Some classes tell the story of one student from the first
test to the last, so run those as a whole (`pytest path/to/test_file.py::TestClass`).

**PostgreSQL.** The session creates a brand-new database `syllabix_test_<pid>` on the server named by
`TEST_DATABASE_URL` (falls back to `DATABASE_URL`, then `postgresql://sp:sp@localhost/spdb`), applies every
migration from scratch, and drops it at the end; migration-lock scenarios get their own scratch databases.
Your development database is never touched. Without a reachable server, integration and e2e tests skip
with the reason.

**When something fails.** The failures in the integration tests are real ones, so the transaction is aborted as it
would be in production. The fixtures are in integration/conftest.py: `times_out("FROM events")` lets PostgreSQL cancel
every query with this text, `refuses_writes("events")` is a full disk, `account_deleted_meanwhile` is a student who
deletes the account in another tab, and `meet(module, "name")` holds two requests until both are through that
function, which makes a race certain instead of likely. `start_demo()` is a visitor who presses "Try Live Demo".

**Two rule engines.** Python's is the reference. If you change the rule language on purpose, write its answers for the
Go tests anew (`python tests/support/rule_answers.py`) and make engine-go/ agree; see engine-go/README.md.

**Browsers.** Playwright comes from the environment (`npm i -g playwright && npx playwright install chromium`).
The pages load nothing from anybody else but their typeface (Google Fonts); the e2e harness (tests/e2e/lib.js)
leaves that out and fails on any other external request, so browser runs are hermetic. A failed browser
test leaves a picture of the page in `tests/e2e/.out/`; with `E2E_TRACE=1` also a recording of every step before
it (`npx playwright show-trace tests/e2e/.out/<name>.zip`).

## On GitHub

`.github/workflows/ci.yml` runs on every pull request and every push to `main`:

| job | what it checks |
|---|---|
| Migrations and tests | `flask init-db` on an empty PostgreSQL 16, twice; everything but the browser tests on Python 3.12, with at least 99 % of `backend/` covered |
| Browser tests (once those pass) | `pytest -m e2e`; after a failure the pictures and recordings are attached to the run as `browser-failures` |
| Cold start on half a processor (once the tests pass) | `python tests/smoke.py`: `docker-compose.yml` with an empty database; then the engine is killed, the database stopped, the engine switched off, a backup restored |
| Go sidecar | `gofmt`, `go vet`, `go test -race`; the container image builds, stays under 15 MB and starts |

A skipped test counts as a failure there (`CI` is set), so a missing browser can't pass for a green run. The same
check on your own computer:

```bash
pytest -m "not e2e" -n 4 --dist loadfile --cov --cov-fail-under=99
```

## Guards that run on every test

* **Hidden 500s:** the app turns any unexpected exception into a generic 500 so users never see a trace; an
  integration test fails if that happened during it (mark `allows_500` when a test injects a failure).
* **Leaked connections:** an integration test fails if it leaves a pooled PostgreSQL connection checked out.
* **Network:** no test talks to OpenAI, Resend, Google, Microsoft, Apple or a CDN; every boundary is faked.
* **Every Lisp builtin has a case:** unit/test_lisp_builtins.py fails if a builtin is registered without one.
* **No fixed sleeps:** tests wait on conditions (Playwright's waits, `e2e/jsdom/wait.js`, polling with a
  deadline); unit/test_static_contract.py fails if a `sleep(…)` or `waitForTimeout(…)` comes back.

## Where the old suites went

| before (standalone scripts, run by hand or by run_*.sh) | now |
|---|---|
| test_lisp_engine.py, test_symbolic_mcts.py, test_planner_nlp.py, test_telemetry_engine.py, test_fsrs_scheduler.py, test_crisis_recovery.py, test_analytics_engine.py | unit/ (same names) |
| test_focus_cockpit.py | unit/test_telemetry_engine.py, unit/test_fsrs_scheduler.py, unit/test_focus_drift.py |
| intel_scheduler.py | unit/test_mcts_scheduler.py + integration/test_rebalance_api.py (load_inputs) |
| intel_ingest.py | unit/test_relative_dates.py, unit/test_task_dag.py, unit/test_syllabus_ingest.py, integration/test_syllabus_api.py |
| intel_chat.py, intel_terra_upgrades.py | unit/test_ai_payloads.py, integration/test_ai_chat.py, integration/test_rebalance_api.py |
| intel_revisions.py | integration/test_revisions.py, integration/test_rebalance_api.py |
| intel_rules.py, intel_planner.py, intel_cognitive.py, intel_focus.py, intel_analytics.py | integration/test_{rules,planner,cognitive,focus,analytics}_api.py |
| intel_sync.py, mc1_google/microsoft/apple/ics/routes.py, mc1_apple_stub.py | integration/calendar/*, unit/test_calendar_providers.py, support/calendar_fakes.py |
| intel_/mc1_/part4_migration_lock.py | integration/test_migrations.py (one parametrised module) |
| part1_smoke.py, backend/auth_email_smoke.py (never run by any runner) | integration/test_auth_flows.py |
| backend/mail_engine_smoke.py (never run by any runner) | integration/test_email_flows.py |
| part2_dashboard.py | integration/test_dashboard.py, unit/test_static_contract.py |
| part4_onboarding.py | integration/test_onboarding.py, unit/test_static_contract.py |
| browser/*.test.js + dump_*.py | e2e/jsdom/*.test.js + e2e/test_jsdom_suites.py (fixtures generated per run), unit/js/planner_nlp.test.js |
| (new) | property/*, unit/test_lisp_builtins.py, unit/test_validator.py, integration/test_security.py, integration/test_edge_cases.py, integration/test_settings_api.py, integration/test_sample_semester.py, e2e/journey.e2e.js, e2e/first_run.e2e.js, e2e/themes.e2e.js |

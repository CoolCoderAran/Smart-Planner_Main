<p align="center"><img src="static/logo-wordmark-light.svg" alt="Syllabix" height="56"></p>

<p align="center"><b>Turn a messy syllabus into a conflict-free week.</b></p>

<p align="center"><a href="https://github.com/CoolCoderAran/Smart-Planner_Main/actions/workflows/ci.yml"><img src="https://github.com/CoolCoderAran/Smart-Planner_Main/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI"></a></p>

> An intelligent, full-stack student productivity suite featuring natural language task shortcuts, automated study scheduling via Syllabix AI, custom focus sessions, and bidirectional Google Calendar integration. 

---

## 🌐 Live Application
Deploy it on Render (or any host that runs Flask + PostgreSQL) and put your production URL here.

---

## 📸 Overview

Managing academic deadlines, extra-curriculars, and study schedules can quickly overwhelm students. **Syllabix** bridges this gap by combining fast task capturing with an AI assistant (**Terra**) that transforms multi-day assignment goals into structured, realistic study blocks.

---

## ✨ Key Features

- **⚡ Fast Task Entry & Shortcuts**: Enter tasks using natural language shortcuts (e.g., `p1 tomorrow` for high-priority tasks due the next day).
- **🤖 Syllabix AI Assistant**: Multi-turn conversational planning assistant powered by OpenAI (`gpt-6-luna`) that breaks down complex homework assignments and proposes schedule blocks. Replies use OpenAI Structured Outputs (strict Pydantic schemas), stream over Server-Sent Events, and conversations are stored server-side so they follow you across devices. A missing `OPENAI_API_KEY`, a refusal or a timeout each get a clear UI state.
- **🧠 Syllabix Intelligence v2**:
  - **Rebalance**: a Monte Carlo Tree Search (UCT) scheduler re-plans Syllabix study blocks around your calendar (500–2000 iterations, 250–500 ms cap). It respects task prerequisites, working hours and days, busy events and buffers (default 15 min, minimum 10). Free/busy comes from each calendar (Google transparency, Outlook showAs, ICS TRANSP), so a holiday marked free leaves the day open while a busy all-day event blocks it; hidden calendars are ignored. It returns *Recommended*, *Balanced Pacing* and *Front-Loaded Before Exams* plans with per-day load and risk, shown in your profile timezone. Your own events are never moved, and a plan goes stale (instead of overwriting anything) if you move a study block or your calendar changes before you apply it.
  - **Syllabus import**: from a PDF (pypdf) or pasted text. Relative dates ("due Friday", "next Tuesday", "Week 3", "end of month") are resolved deterministically against today, your timezone and the semester start, and prerequisites are validated as a DAG.
  - **Undo / restore**: every AI change is a revision with per-item snapshots and checksums. A 3-way check flags anything you edited afterwards and lets you keep your edit or overwrite it. Undoing a task also removes the study blocks scheduled for it, and restore brings them back. Synced Google, Outlook and iCloud events are updated or deleted on the provider, never orphaned.
  - **Metrics**: model, latency, tokens, MCTS iterations, reward and status are logged per request to `ai_request_metrics` (latest 500 rows per user).
- **⏱️ Focus Mode & Soundscapes**: Built-in Pomodoro, Deep Work, and Exam Crunch focus timers with persistent state restoration across browser reloads.
- **📅 Google Calendar Sync**: OAuth 2.0 integration to sync focus blocks and deadlines directly with Google Calendar.
- **🎮 Gamification & Achievements**: Dynamic achievement tracking for study streaks, session counts, and focus time milestones.
- **📖 Quick Start**: `/docs` has quick-add and `/rule` examples to copy, how the scheduler thinks, and export/import; `?` lists the keyboard shortcuts on every page.
- **🔒 Cross-User Security**: Strict IDOR protection, session isolation, user-scoped local storage, and CSRF token validation on all state-modifying endpoints.

---

## 🛠️ Tech Stack

- **Backend**: Python 3.12+, Flask, PostgreSQL, Psycopg 3 connection pooling
- **Frontend**: Vanilla JavaScript (ES6+), Modern CSS (`hub.css`), Jinja2 Templates, Lucide Icons
- **APIs & Integrations**: OpenAI API, Google Calendar API (OAuth 2.0)
- **Deployment & Hosting**: Render

---

## 📁 Repository Structure

```text
syllabix/
├── backend/
│   ├── ai.py               # Syllabix Intelligence AI route handlers & prompt logic
│   ├── intelligence.py     # /api/intelligence: rebalance, syllabus import, revisions
│   ├── mcts_scheduler.py   # MCTS (UCT) study-block optimizer (pure, no I/O)
│   ├── scheduling_data.py  # Loads optimizer inputs from PostgreSQL; scheduling preferences
│   ├── rebalance.py        # Applies a plan as one revision through the calendar outbox
│   ├── revisions.py        # Conflict-safe undo/restore of every AI change
│   ├── syllabus_ingest.py  # Syllabus PDF/text -> tasks + prerequisite DAG
│   ├── relative_dates.py   # Deterministic "due Friday" / "Week 3" resolver
│   ├── task_dag.py         # DAG validation and cycle breaking
│   ├── openai_client.py    # Structured Outputs wrapper, streaming and error mapping
│   ├── engine_client.py    # Client of the Go sidecar, with Python as the fallback
│   ├── ai_metrics.py       # ai_request_metrics logging
│   ├── app.py              # Flask app factory & core blueprint registration
│   ├── api.py              # Reading requests and answering with errors, shared by all endpoints
│   ├── auth.py             # User authentication & session management
│   ├── config.py           # Every environment variable, typed (see .env.example)
│   ├── db.py               # Canonical database schema & connection helper
│   ├── sample_seeder.py    # The sample semester of new accounts and of `seed-demo`
│   ├── focus.py            # Focus mode session management
│   ├── guide.py            # /docs and the keyboard shortcut list
│   ├── password_reset.py   # Tokens of "Forgot password?" links
│   ├── planner.py          # Task CRUD & subtask recursive logic
│   └── validator.py        # Schedule payload validation
├── static/
│   ├── logo.svg            # Syllabix mark (also favicon.svg, logo-wordmark*.svg, PNG/ICO exports)
│   ├── shell.css           # Shared workspace shell (rail, topbar, drawers)
│   ├── ai.js               # Syllabix Intelligence AI frontend chat controller (threads + SSE)
│   ├── intelligence.js     # Rebalance / Syllabus / History panels
│   ├── study.js            # Focus session timer & audio controls
│   ├── hub.css             # Main stylesheet & theme definitions
│   └── planner_app.js      # Planner: task list, inspector, batch bar, quick add
├── templates/              # Jinja2 HTML layout templates
├── engine-go/              # Optional Go sidecar: schedule search, rule checks, AI streaming
├── tests/                  # pytest suite: unit, property, integration, e2e
├── .github/workflows/      # CI: migrations on an empty database, all tests, coverage floor
├── .env.example            # Environment setup template
├── .gitignore              # Repository exclusions
├── build.sh                # Production build pipeline (compiles Tailwind)
├── README.md               # Repository documentation
└── requirements.txt        # Python package dependencies
```

---

## 🚀 Quickstart Guide

### Prerequisites
- **Python**: `3.12` or higher installed
- **Git**: Installed on your system

### Local Installation

1. **Clone the repository:**
   ```bash
   git clone https://github.com/<your-username>/syllabix.git
   cd syllabix
   ```

2. **Set up a virtual environment:**
   ```bash
   python -m venv venv
   source venv/bin/activate  # On Windows: venv\Scripts\activate
   ```

3. **Install dependencies:**
   ```bash
   pip install -r requirements.txt
   ```

4. **Configure environment variables:**
   ```bash
   cp .env.example .env
   ```
   Edit `.env` to include your Flask `SECRET_KEY`, PostgreSQL `DATABASE_URL`, `OPENAI_API_KEY`, and Google OAuth credentials (the same client powers **Continue with Google** sign-in and Calendar connect; see `.env.example` for the two redirect URIs to register).

5. **Create a PostgreSQL database** and set `DATABASE_URL` to its connection URL. Then apply versioned schema migrations:
   ```bash
   flask --app backend/app.py init-db
   ```
   The application requires PostgreSQL; there is no SQLite fallback. Back up and migrate any existing SQLite data before switching production traffic.

6. **Build the landing-page CSS** (needs Node 18+):
   ```bash
   npm ci
   npx tailwindcss --config tailwind.config.js --input frontend/landing-tailwind.src.css --output static/landing-tailwind.css --minify
   ```
   This compiles Tailwind into `static/landing-tailwind.css` (generated, not committed). On Render, `build.sh` does this for you.

7. **Run the development server:**
   ```bash
   python backend/app.py
   ```
   Navigate to `http://127.0.0.1:5000` in your web browser.

8. **Look around with a sample semester (optional).**
   ```bash
   flask --app backend/app.py seed-demo
   ```
   This creates the account `demo@example.com`, prints its password once and fills it with everything the pages can show: four weeks of finished work and focus sessions, a research paper and a lab whose steps wait for each other, a week with more work than fits, three active Lisp rules, three exams in spaced repetition and study blocks for the next two days. A second run changes nothing; `--fresh` moves the semester to today, `--mode finals_crunch` is the busiest version, `--help` lists the rest. Students who sign up can load the same semester in the welcome steps, and remove it with **Clear sample data & start fresh**.

9. **Run the tests.** They create a database of their own on this server and drop it afterwards (see `tests/README.md`):
   ```bash
   pip install -r requirements-dev.txt
   TEST_DATABASE_URL=postgresql://user:pw@localhost/postgres pytest -n 4 --dist loadfile
   ```

10. **Optional: the Go sidecar.** On a small server it makes Rebalance and Rescue 5 to 20 times faster and keeps every other page responsive meanwhile. Without it everything runs in Python. See [`engine-go/README.md`](engine-go/README.md).

---

## 🛡️ Security Features

- **CSRF Protection**: All state-changing requests (`POST`, `PUT`, `DELETE`) require valid CSRF headers.
- **Password Resets**: single-use links that last 30 minutes. The database only has the SHA-256 of their tokens, the answer never tells whether an address has an account, and a new password signs every browser out. They need a mail server: `SMTP_*` (or `RESEND_API_KEY`), `EMAIL_FROM` and `APP_BASE_URL`, see `.env.example`.
- **Data Isolation**: Database operations enforce ownership checks on `user_id` to prevent horizontal privilege escalation (IDOR).
- **Chat History Scoping**: conversations are stored server-side per user (`chat_threads` / `chat_messages`) with ownership checks on every route. A legacy browser-only history (`terra_chat_history_<username>`) is imported once and then removed from `localStorage`.
- **XSS-safe AI output**: model and user text is rendered with `textContent`, never `innerHTML`.

---

## 📜 License

GNU Affero General Public License v3, see [`LICENSE`](LICENSE).

## 🎨 Brand

The Syllabix mark is an **S** drawn from syllabus lines with an amber deadline dot. Source files live in `static/`:
`logo.svg` / `favicon.svg` (mark), `logo-wordmark.svg` (for dark backgrounds), `logo-wordmark-light.svg` (for light backgrounds), plus `logo-512.png`, `icon-192.png`, `apple-touch-icon.png` and `favicon.ico`. Templates use the macros in `templates/partials/brand.html`.

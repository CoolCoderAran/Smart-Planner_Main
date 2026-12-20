<p align="center"><img src="static/logo-wordmark-light.svg" alt="Syllabix" height="56"></p>

<p align="center"><b>Turn a messy syllabus into a conflict-free week.</b></p>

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
  - **Rebalance**: a Monte Carlo Tree Search (UCT) scheduler re-plans Syllabix study blocks around your calendar (500–2000 iterations, 250–500 ms cap). It respects task prerequisites, working hours and days, busy events (all-day events block the day; hidden calendars are ignored) and buffers (default 15 min, minimum 10). It returns *Recommended*, *Balanced Pacing* and *Front-Loaded Before Exams* plans with per-day load and risk. Your own events are never moved.
  - **Syllabus import**: from a PDF (pypdf) or pasted text. Relative dates ("due Friday", "next Tuesday", "Week 3", "end of month") are resolved deterministically against today, your timezone and the semester start, and prerequisites are validated as a DAG.
  - **Undo / restore**: every AI change is a revision with per-item snapshots and checksums. A 3-way check flags anything you edited afterwards and lets you keep your edit or overwrite it. Synced Google, Outlook and iCloud events are updated or deleted on the provider, never orphaned.
  - **Metrics**: model, latency, tokens, MCTS iterations, reward and status are logged per request to `ai_request_metrics`.
- **⏱️ Focus Mode & Soundscapes**: Built-in Pomodoro, Deep Work, and Exam Crunch focus timers with persistent state restoration across browser reloads.
- **📅 Google Calendar Sync**: OAuth 2.0 integration to sync focus blocks and deadlines directly with Google Calendar.
- **🎮 Gamification & Achievements**: Dynamic achievement tracking for study streaks, session counts, and focus time milestones.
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
│   ├── intelligence.py     # /api/intelligence: rebalance, syllabus import, revisions, metrics
│   ├── migrations/         # intelligence_v2.sql (applied by `flask init-db` and lazily at startup)
│   ├── services/           # MCTS scheduler, date resolver, DAG, revisions, OpenAI client, metrics
│   ├── app.py              # Flask app factory & core blueprint registration
│   ├── auth.py             # User authentication & session management
│   ├── db.py               # Canonical database schema & connection helper
│   ├── focus.py            # Focus mode session management
│   ├── planner.py          # Task CRUD & subtask recursive logic
│   └── validator.py        # Schedule payload validation
├── static/
│   ├── logo.svg            # Syllabix mark (also favicon.svg, logo-wordmark*.svg, PNG/ICO exports)
│   ├── shell.css           # Shared workspace shell (rail, topbar, drawers)
│   ├── ai.js               # Syllabix Intelligence AI frontend chat controller (threads + SSE)
│   ├── intelligence.js     # Rebalance / Syllabus / History panels
│   ├── focus.js            # Focus session timer & audio controls
│   ├── hub.css             # Main stylesheet & theme definitions
│   └── planner.js          # Task manager frontend controller
├── templates/              # Jinja2 HTML layout templates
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
   flask init-db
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
   python app.py
   ```
   Navigate to `http://127.0.0.1:5000` in your web browser.

8. **Run the tests** against a THROWAWAY PostgreSQL database:
   ```bash
   DATABASE_URL=postgresql://user:pw@localhost/syllabix_test python -m pytest tests -q   # Intelligence v2 suites
   DATABASE_URL=postgresql://user:pw@localhost/syllabix_test bash tests/run_megacycle1.sh # calendar sync suites
   ```

---

## 🛡️ Security Features

- **CSRF Protection**: All state-changing requests (`POST`, `PUT`, `DELETE`) require valid CSRF headers.
- **Data Isolation**: Database operations enforce ownership checks on `user_id` to prevent horizontal privilege escalation (IDOR).
- **Chat History Scoping**: conversations are stored server-side per user (`chat_threads` / `chat_messages`) with ownership checks on every route. A legacy browser-only history (`terra_chat_history_<username>`) is imported once and then removed from `localStorage`.
- **XSS-safe AI output**: model and user text is rendered with `textContent`, never `innerHTML`.

---

## 📜 License

Add a `LICENSE` file for the license you choose before publishing.

## 🎨 Brand

The Syllabix mark is an **S** drawn from syllabus lines with an amber deadline dot. Source files live in `static/`:
`logo.svg` / `favicon.svg` (mark), `logo-wordmark.svg` (for dark backgrounds), `logo-wordmark-light.svg` (for light backgrounds), plus `logo-512.png`, `icon-192.png`, `apple-touch-icon.png` and `favicon.ico`. Templates use the macros in `templates/partials/brand.html`.

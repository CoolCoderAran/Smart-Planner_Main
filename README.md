<p align="center"><img src="static/logo-wordmark-light.svg" alt="Syllabix" height="56"></p>

<p align="center"><b>Turn a messy syllabus into a conflict-free week.</b></p>

<p align="center"><a href="https://github.com/CoolCoderAran/Smart-Planner_Main/actions/workflows/ci.yml"><img src="https://github.com/CoolCoderAran/Smart-Planner_Main/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI"></a></p>

Syllabix is a planner for students: type tasks the way you say them, import a syllabus, and let the scheduler find study times
around your calendar. You see why every block is where it is, and every change can be undone.

- **Planner** with natural quick add (`Essay draft p1 tomorrow 45m`), typed or spoken, there and on the dashboard; subtasks,
  prerequisites and recurring tasks
- **Rebalance week** and **Rescue my week**: a tree search plans study blocks around busy times, buffers and prerequisites. A student's
  own events are never moved.
- **Energy today**: low, okay or high. One tap on the dashboard makes the day lighter or gets ahead, within deadlines, rules and the
  student's daily limit. Only the latest level is stored.
- **Rules** of one's own ("No math after 7 PM") in a small sandboxed Lisp
- **Syllabus import** from a PDF or text, and **Syllabix AI**, a chat that proposes schedules (both need an OpenAI key). With an
  AssemblyAI key the chat also has a microphone that turns what you say into a clean message.
- **Calendars**: two-way sync with Google, Outlook and iCloud, and .ics links
- **Weekly Reset**: a minute to see what got done and to move or archive the rest, without a word about what was missed
- **Focus Mode**, spaced repetition, statistics, badges, four themes. `/docs` explains it to students.
- **Live demo** without signing up: one click on the landing page opens a planner with a full sample semester

**Built with** Python 3.12+, Flask, PostgreSQL (Psycopg 3), plain JavaScript and CSS, and an optional helper in Go for small servers.

## Run it on your computer

You need Python 3.12+, PostgreSQL and Node 18+.

```bash
python -m venv .venv && source .venv/bin/activate && pip install -r requirements.txt
```
```bash
cp .env.example .env
```

Fill in `SECRET_KEY` and `DATABASE_URL` in `.env`; the file explains every setting. Then create the tables, build the CSS and start:

```bash
flask --app backend/app.py init-db
```
```bash
npm ci && npx tailwindcss --config tailwind.config.js --input frontend/landing-tailwind.src.css --output static/landing-tailwind.css --minify
```
```bash
python backend/app.py
```

It is at <http://127.0.0.1:5000>. `flask --app backend/app.py seed-demo` makes a permanent account with a full semester (`--help` has more).
Without a mail server, the links of mails are written to the log.

### With and without the Go engine

The engine searches schedules and checks rules in a fraction of the time. The results are the same, and it is never required: when it
is off, down or slow, Python does the work.

```bash
(cd engine-go && go build -o ../bin/engine ./cmd/engine) && FLASK_ENV=development ./start.sh
```

`start.sh` runs the site as a server does, at <http://127.0.0.1:8000>, with the engine beside it. `USE_GO_ENGINE=0 ./start.sh` leaves it out, and
`python backend/app.py` does that by default. More in [engine-go/README.md](engine-go/README.md).

## Tests

```bash
pip install -r requirements-dev.txt && npm ci --prefix tests/e2e
```
```bash
TEST_DATABASE_URL=postgresql://user:pw@localhost/postgres pytest -n 4
```
```bash
cd engine-go && go test -race ./...
```

They make a database of their own and drop it afterwards. `pytest --cov` measures coverage (CI asks for 99 %), `python tests/smoke.py` starts the
real containers on half a processor, stops the database, kills the engine and restores a backup. More in [tests/README.md](tests/README.md).

## Deploy

[RELEASE_CHECKLIST.md](RELEASE_CHECKLIST.md) goes through a launch step by step. The parts:

| | |
|---|---|
| [`Dockerfile`](Dockerfile) | one image with Flask, Gunicorn and the engine, for any host. It needs `DATABASE_URL` and `SECRET_KEY`. |
| [`docker-compose.yml`](docker-compose.yml) | that image and a PostgreSQL on one machine: `docker compose up -d --build` |
| [`start.sh`](start.sh) | what runs in it: updates the schema, then Gunicorn with the engine beside it |
| [`gunicorn.conf.py`](gunicorn.conf.py) | sized for half a processor and 512 MB (it uses about 100) |
| `GET /healthz` | `200`, or `503` while the database is away. Also says whether the engine is `up`, `down` or `off`. |

**Render:** a Web Service with the runtime *Docker* and the health check path `/healthz`; Render sets `PORT`. (With the Python runtime: build with
`./build.sh`, start with `./start.sh`.)

**Back to Python alone:** set `USE_GO_ENGINE=0` and restart, about 10 seconds. Nobody is logged out.

**More processors:** one process for each, for example `WEB_CONCURRENCY=4` and `WEB_CPUS=4`, and about 100 MB for each. PostgreSQL has to allow
`WEB_CONCURRENCY` x (`DB_POOL_SIZE` + 4) connections, twice that during a deploy.

## The live demo

"Try Live Demo (No Sign-Up)" on the landing and the login page gives a visitor an account of their own with the sample semester
([`backend/demo.py`](backend/demo.py)). It is a row of `users` marked `is_demo`, and a guest can use only what is listed there: no
mail, no password, no address, no connections to other services. Whatever is added to the app is closed to guests until it is put on
that list.

It ends with "Exit Demo" or after 24 hours. **Nothing has to be set up for the cleanup:** old demo accounts are deleted when the server
starts and whenever somebody starts a demo. To have them gone within the hour on a quiet site as well, run this every hour from cron:

```bash
flask --app backend/app.py cleanup-demo
```

With Docker Compose that is `docker compose exec -T web python -m flask --app backend/app.py cleanup-demo`.

Limits: 10 demos a minute, 30 an hour and 60 a day from one address (a class can try it together), 1,000 a day in all, which is about
90 MB; 20 AI requests a day from one address and 200 in all, the most that guests can spend of your OpenAI budget. `DEMO_MODE=0` and a restart switch
the demo off and delete its accounts.

## Feedback and the funnel

There is no analytics service and no tracking script. Both answers are in your own PostgreSQL.

What students wrote under "Feedback / Report a bug", newest first:

```sql
SELECT created_at, user_id IS NULL AS from_the_demo, kind, route, message FROM user_feedback ORDER BY created_at DESC LIMIT 50;
```

How many of the accounts of each week got how far (`backend/milestones.py` says what counts):

```sql
SELECT date_trunc('week', u.created_at)::date AS signed_up,
       count(DISTINCT u.id) AS accounts,
       count(*) FILTER (WHERE m.endpoint = 'milestone:onboarding_completed' AND m.status = 'ok') AS welcome_steps,
       count(*) FILTER (WHERE m.endpoint = 'milestone:first_task') AS task,
       count(*) FILTER (WHERE m.endpoint = 'milestone:first_rule') AS rule,
       count(*) FILTER (WHERE m.endpoint = 'milestone:first_focus_session') AS focus,
       count(*) FILTER (WHERE m.endpoint = 'milestone:first_rescue') AS rescue
  FROM users u LEFT JOIN ai_request_metrics m ON m.user_id = u.id AND m.endpoint LIKE 'milestone:%' AND m.status <> 'backfilled'
 WHERE NOT u.is_demo
 GROUP BY 1 ORDER BY 1 DESC;
```

A milestone holds the account's number and the time, nothing that was typed. Accounts from before this was counted are marked
`backfilled` and left out here. Feedback and milestones are deleted together with the account.

## Security

- Every query is bound to the logged-in student, every change needs a CSRF token, and sessions end everywhere when a password changes.
- Password reset links work once and for 30 minutes; the database only has their hashes, and the logs leave them out.
- Stored calendar logins are encrypted. Calendar links can't reach the server's own network.
- The engine listens on loopback only. The container runs without root, without capabilities and with a read-only file system.

## Where things are

`backend/` Flask app, one module per topic, with `config.py` for all settings and `db.py` for the schema · `backend/migrations/` numbered SQL files · `templates/`, `static/`
pages · `engine-go/` the engine · `tests/` unit, property, integration and browser tests · [`DESIGN_RULES.md`](DESIGN_RULES.md) how pages look
and behave; read it before changing one

## License

GNU Affero General Public License v3, see [`LICENSE`](LICENSE).

## Brand

The Syllabix mark is an **S** drawn from syllabus lines with an amber deadline dot. Source files live in `static/`:
`logo.svg` / `favicon.svg` (mark), `logo-wordmark.svg` (for dark backgrounds), `logo-wordmark-light.svg` (for light backgrounds), plus `logo-512.png`, `icon-192.png`, `apple-touch-icon.png` and `favicon.ico`. Templates use the macros in `templates/partials/brand.html`.

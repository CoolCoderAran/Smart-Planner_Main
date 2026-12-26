# Release checklist

Ten steps from a green `main` to students on the site. Steps 1 to 6 are for the first launch, 7 to 10 for every release.
The commands are for Docker Compose; for Render see the notes in [README.md](README.md#deploy).

- [ ] **1. Secrets.** `cp .env.example .env`, then fill in `SECRET_KEY`, `POSTGRES_PASSWORD` and `CALENDAR_ENCRYPTION_KEY`, each a new
      one (the file has the commands). Keep a copy in a password manager: with another `SECRET_KEY` everyone is logged out,
      and without the calendar key every calendar has to be connected again. `.env` never goes into Git.
- [ ] **2. Address and HTTPS.** Set `APP_BASE_URL=https://...`. The site listens on `127.0.0.1:8000`; put a reverse proxy with a
      certificate in front (Caddy, nginx). The session cookie needs HTTPS. The proxy has to set `X-Forwarded-For`, must not buffer
      `text/event-stream` (chat), and needs to accept uploads of 25 MB (syllabus PDFs). `TRUSTED_PROXY_COUNT` is the number of proxies.
- [ ] **3. Mail.** Set `EMAIL_FROM` and `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASS` (or `RESEND_API_KEY`), and publish the SPF and
      DKIM records your mail provider gives you. Then use "Forgot password?" with your own address: the mail has to arrive, and
      not in the spam folder.
- [ ] **4. Login with Google, calendars and AI**, as far as you offer them. Register `/auth/google/callback`, `/api/calendar/google/callback` and
      `/api/calendar/microsoft/callback` with Google and Microsoft. Connect one real calendar of each kind, then create, move
      and delete an event on both sides. Set `OPENAI_API_KEY` and a monthly spending limit at OpenAI.
      For the microphone in the chat, set `ASSEMBLYAI_API_KEY`. The key's account should be on a paid plan with *Data Controls* set to
      no model training: then AssemblyAI keeps neither recordings nor texts. (On its servers in the EU, which Syllabix uses, it trains
      no models either way; the privacy policy says so.) Say a sentence with a correction in it: "Friday, no, Monday".
- [ ] **5. Backups.** Run the backup below every day and copy it to another machine. Restore one now, before you need it.
- [ ] **6. Monitoring.** Have an outside service ask `https://.../healthz` every minute. `200` is good, `503` means the database is away.
      `"engine": "down"` is no emergency (Python does its work), but look into the log.
- [ ] **7. Tests are green:** all three jobs of [CI](.github/workflows/ci.yml) on the commit you release, and `python tests/smoke.py`.
- [ ] **8. Back up, then release:** `git pull && docker compose up -d --build`. The schema is brought up to date before the first
      request. If that fails, it is rolled back and the site doesn't start: go back to the last version (step 10) and read the log.
- [ ] **9. Look at it:** `curl -s localhost:8000/healthz` says `{"database":"up","engine":"up","status":"ok"}`. Sign up with a new address,
      add a task, press “Rebalance week”, pick a level under "Energy today?" and undo it, start a focus session. Say a task into the
      microphone, also on a phone: the tests only have a stand-in for speech recognition. In a private window: "Try Live Demo",
      then "Exit Demo".
- [ ] **10. Know the way back:** see below. Watch `docker compose logs -f web` for the first hour.

## Back up and restore

```bash
docker compose exec -T db pg_dump -U syllabix -Fc syllabix > "syllabix-$(date +%F).dump"
```

Into a new database first, to see that the file is good:

```bash
docker compose exec -T db createdb -U syllabix restored
```
```bash
docker compose exec -T db pg_restore -U syllabix --no-owner --exit-on-error -d restored < syllabix-2027-01-04.dump
```

In an emergency, stop the site, swap the databases and start it again:

```bash
docker compose stop web
```
```bash
docker compose exec -T db psql -U syllabix -d postgres -c 'ALTER DATABASE syllabix RENAME TO broken' -c 'ALTER DATABASE restored RENAME TO syllabix'
```
```bash
docker compose start web
```

With a hosted database, use the backups of the host, or `pg_dump` with its URL.

## The way back

| What is wrong | What to do | How long |
|---|---|---|
| Plans or rules look odd, `"engine": "down"` | `USE_GO_ENGINE=0 docker compose up -d web`, and the same line in `.env`. Python gives the same results, only slower. | about 10 seconds; nobody is logged out |
| The new version is broken | `git checkout <last good commit> && docker compose up -d --build web`. All migrations so far only add things, so the previous version works with the new schema. | a minute or two |
| Data is damaged | Restore the last backup, as above. | minutes |
| The database is away | Nothing. Pages say "Back in a moment" (503), and the site is back a few seconds after the database. | |

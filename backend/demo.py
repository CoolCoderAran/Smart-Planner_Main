"""The guest demo, "Try Live Demo (No Sign-Up)": for a day, a visitor gets an account of their own with the sample semester in it.

    POST /demo         makes the account, signs the visitor in to it and opens the planner        (both routes: app.py)
    POST /demo/exit    deletes it, and back to the landing page

A guest is a row of ``users`` like every student, marked ``is_demo``, so all that keeps two students apart keeps a guest
apart from them as well. On top of that:

* What isn't listed is closed. A guest can use PUBLIC and OPEN and nothing else, also of what is added to the app later.
  Closed is everything that sends mail, touches an address or a password, or reaches out to other services.
* Nobody is there. The address ends in ``.invalid``, where no mail can go and email_service sends none, and there is no
  password to sign in with or to reset. The database refuses anything else for a guest (migration 0010).
* Limits count by place and not by account (``throttle.who``), or every new demo would bring new ones.
* It ends. After DEMO_HOURS the session is over (auth.py), and the account goes with everything in it: when the visitor
  leaves, with the next demo that is started, when the server starts, or with ``flask cleanup-demo``.
"""
import secrets

from flask import request

import auth
import db
import sample_seeder
import throttle
from auth import DEMO_HOURS
from timezones import zone

STUDY_MODE = "balanced"
_HOUR, _DAY = 60 * 60, 24 * 60 * 60
# (how many, in how many seconds)
STARTS = ((10, 60), (30, _HOUR), (60, _DAY))    # from one place, which may be a school with a class that tries it together
ALL_STARTS = ((30, 60), (1000, _DAY))           # from everywhere: a demo takes about 0.2 s of a processor and 90 KB
CHANGES = (2000, _DAY)                          # from one place, so that nobody can fill the database through a demo
BATCH = 50                                      # accounts deleted in one short transaction
NOTE = "Sample data. It goes when the demo ends."

# Endpoints and whole blueprints. First what works without an account, and so doesn't depend on who is signed in. The ways to an
# account of one's own are here: they go by a password or a signed link, never by the session of a guest.
PUBLIC = frozenset({
    "static", "health", "home", "about", "terms", "privacy", "contact", "favicon", "calendar_feed.private_feed",
    "login", "signup", "logout", "google_signin", "google_signin_callback", "forgot_password", "reset_password", "verify_email",
    "unsubscribe", "start_demo", "exit_demo",
})
# And this is the demo: it only ever touches the rows of the account that asks.
OPEN = frozenset({
    "dashboard", "calendar_page", "analytics_page", "get_analytics_data", "settings",
    "planner", "planner_view", "task_export", "calendar", "calendar_feed.export_ics", "focus", "focus_cockpit", "analytics_api",
    "rules", "cognitive", "intelligence", "energy", "weekly_reset", "onboarding", "feedback", "guide",
    "ai.ai_page", "ai.ai_status", "ai.threads", "ai.thread_messages", "ai.delete_thread", "ai.ai_chat", "ai.ai_chat_stream",
    "ai.accept_proposed_task",
    "settings_api.read_settings", "settings_api.write_settings", "settings_api.reset_settings", "settings_api.usage_summary",
    "settings_api.clear_data", "settings_api.export_data",
    "calendar_hub.list_connections", "calendar_hub.google_status", "calendar_hub.subscription_info", "calendar_hub.stats",
    "calendar_hub.sync_history",
})


def refusal():
    """What to tell a guest who asks for something that isn't part of the demo, or for too much: (message, code, status).
    None for everything else and everybody else."""
    asked = {request.endpoint, request.blueprint}
    if request.endpoint is None or asked & PUBLIC or not auth.is_guest():
        return None
    if not asked & OPEN:
        return "This isn’t part of the demo. Create a free account to use it.", "NOT_IN_DEMO", 403
    if request.method not in ("GET", "HEAD", "OPTIONS") and throttle.acquire(("demo/changes", throttle.visitor(), *CHANGES)):
        return "That’s a lot of changes for a demo. Create a free account to go on.", "RATE_LIMITED", 429
    return None


def wait():
    """0 if this visitor may start a demo now (which takes the slot), else the seconds until they may."""
    return throttle.acquire(*((f"demo/{seconds}", throttle.visitor(), most, seconds) for most, seconds in STARTS),
                            *((f"demos/{seconds}", "everybody", most, seconds) for most, seconds in ALL_STARTS))


def create(conn, tz_name):
    """A new guest and their semester, both or neither: (id, username)."""
    _delete_some(conn, DEMO_HOURS)
    name = f"demo-{secrets.token_hex(16)}"
    guest = conn.execute(
        """INSERT INTO users (is_demo, username, email, password_hash, password_set, display_name, timezone, study_mode,
                              onboarding_completed, created_at)
           VALUES (TRUE, %s, %s, %s, FALSE, 'Guest', %s, %s, TRUE, now() AT TIME ZONE 'UTC') RETURNING id""",
        (name, f"{name}@demo.invalid", f"!{secrets.token_hex(32)}",         # no password has a hash like this one
         str(zone(tz_name, "UTC")), STUDY_MODE)).fetchone()["id"]
    sample_seeder.seed_sample_week(guest, STUDY_MODE, conn=conn, semester=True)      # commits
    for table, column in ("planner_tasks", "notes"), ("events", "description"):       # the usual note is about a button on the dashboard
        conn.execute(f"UPDATE {table} SET {column} = %s WHERE user_id = %s AND {column} = %s", (NOTE, guest, sample_seeder.SAMPLE_NOTE))
    conn.commit()
    return guest, name


def leave():
    """End the demo that is open in this browser, if there is one. An account of one's own stays, and stays signed in."""
    if auth.is_guest():
        conn = db.get_db()
        conn.execute("DELETE FROM users WHERE id = %s AND is_demo", (auth.get_authenticated_user_id(),))
        conn.commit()
        auth.sign_out()


def _delete_some(conn, max_age_hours):
    """The oldest ones, in a transaction of its own. Whichever is just being used or deleted by somebody else has to wait.
    (With ``id IN (SELECT ...)`` PostgreSQL may run the inner query again for every row, and then no LIMIT holds.)"""
    gone = conn.execute(
        """DELETE FROM users WHERE is_demo AND id = ANY(ARRAY(
               SELECT id FROM users WHERE is_demo AND created_at < (now() AT TIME ZONE 'UTC') - %s * interval '1 hour'
                ORDER BY created_at LIMIT %s FOR UPDATE SKIP LOCKED))""", (max_age_hours, BATCH)).rowcount
    conn.commit()
    return gone


def cleanup_demo_users(max_age_hours=DEMO_HOURS):
    """Delete the guests who came longer ago than this, with everything they had, and return how many there were. After
    DEMO_HOURS nobody is signed in as one of them any more; with less, demos end that are still in use."""
    removed = 0
    while True:
        with db.get_pool().connection() as conn:
            some = _delete_some(conn, max_age_hours)
        removed += some
        if some < BATCH:
            return removed

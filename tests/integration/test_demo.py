"""The guest demo (backend/demo.py): one click to a planner full of work; what a guest can't do, and that nothing they send ever
reaches a student, by any address of the app; no mail; limits by place; and how it ends: exit, a day, the cleanup.
(What one account must not see of another: test_security.py asks that as a guest, too.)"""
import json
import re

import psycopg
import pytest
from werkzeug.routing import Rule

import ai
import app as appmod
import auth
import db
import demo
import email_service
import feedback
import intelligence
import sample_seeder
import throttle
from support.fakes import completion
from support.mailbox import MailServer

BANNER = "Demo Mode — changes reset automatically • Create a free account to save."
PAGES = ["/dashboard", "/planner", "/calendar", "/ai", "/focus", "/analytics", "/weekly-reset", "/docs", "/settings"]
# Every address that is closed to guests. A new one belongs into demo.OPEN if it only touches the account that asks, else here.
CLOSED = {
    "resend_verification", "subscribe", "api_newsletter",                                                                   # mail
    "settings_api.change_password", "settings_api.revoke_other_sessions", "settings_api.delete_account",                    # the account
    "calendar_hub.google_connect", "calendar_hub.google_callback", "calendar_hub.google_disconnect", "calendar_hub.google_sync",
    "calendar_hub.microsoft_connect", "calendar_hub.microsoft_callback", "calendar_hub.apple_connect", "calendar_hub.ics_import",
    "calendar_hub.sync_everything", "calendar_hub.sync_one", "calendar_hub.update_connection", "calendar_hub.delete_connection",
    "calendar_hub.default_target", "calendar_hub.dismiss_conflict",                                                         # other services
    "calendar_hub.subscription_enable", "calendar_hub.subscription_regenerate", "calendar_hub.subscription_disable",        # a link for anybody
    "voice.listen",                                                            # costs money, and it is somebody's voice
    "ai.import_local_history",                                                 # chats a student has left in this browser long ago
}


@pytest.fixture
def guest(start_demo):
    return start_demo()


@pytest.fixture
def visitor(app, sql):
    """``visitor("203.0.113.7")``: a browser nobody is signed in to -> ``press(path="/demo", **fields)``."""
    def arrive(place):
        browser = app.test_client()
        browser.environ_base["HTTP_X_FORWARDED_FOR"] = place

        def press(path="/demo", script=False, **fields):
            browser.get("/login")
            with browser.session_transaction() as session:
                fields.setdefault("csrf_token", session.get("csrf_token"))
            return browser.post(path, data=fields, headers={"X-Requested-With": "XMLHttpRequest"} if script else {})
        press.browser = browser
        return press
    yield arrive
    sql("DELETE FROM auth_throttle WHERE bucket LIKE 'demo%'")


@pytest.fixture
def demos(sql):
    return lambda: sql.scalar("SELECT count(*) FROM users WHERE is_demo")


@pytest.fixture
def everything(sql):
    """``everything(user_id)``: every row of an account in every table there is, as text."""
    tables = [row["name"] for row in sql("""SELECT DISTINCT conrelid::regclass::text AS name FROM pg_constraint
                                            WHERE contype = 'f' AND confrelid = 'users'::regclass ORDER BY 1""")]
    assert len(tables) > 20

    def look(user_id):
        rows = {table: sql(f"SELECT * FROM {table} WHERE user_id = %s ORDER BY 1, 2, 3", user_id) for table in tables}
        return json.dumps({"users": sql("SELECT * FROM users WHERE id = %s", user_id), **{t: r for t, r in rows.items() if r}}, default=str)
    return look


@pytest.fixture
def student(make_client, sql):
    """Somebody with an account of their own and one of everything in it -> (client, ids)."""
    a = make_client(newsletter_subscribed=False)
    a.email = sql.scalar("SELECT email FROM users WHERE id = %s", a.user_id)
    task = a.post("/planner/add", json={"title": "PRIVATE essay", "due_date": "2030-01-10", "notes": "PRIVATE notes"}).get_json()["task"]["id"]
    ids = {
        "task_id": task,
        "session_id": a.post("/focus/start", json={"task_id": task, "planned_minutes": 25}).get_json()["session_id"],
        "rule_id": a.post("/api/rules", json={"lisp_code": '(defrule private-rule :soft "PRIVATE rule" (task) 0)'}).get_json()["rule"]["id"],
        "event_id": a.post("/api/calendar/events/add", json={"title": "PRIVATE event", "start_time": "2030-01-05T10:00",
                                                             "end_time": "2030-01-05T11:00"}).get_json()["event_id"],
        "revision_id": a.post("/planner/accept-proposal", json={"title": "PRIVATE from the chat"}).get_json()["revision_id"],
        "thread_id": a.post("/api/ai/threads", json={"title": "PRIVATE talk"}).get_json()["thread"]["id"],
        "connection_id": sql.insert("calendar_connections", user_id=a.user_id, provider="google", display_name="PRIVATE calendar", can_write=True),
        "proposal_id": sql.insert("ai_proposals", user_id=a.user_id, kind="rebalance", payload=json.dumps({"options": []})),
    }
    ids["calendar_id"] = ids["connection_id"]
    a.post("/api/feedback", json={"message": "PRIVATE feedback", "route": "/planner"})
    return a, ids


# --------------------------------------------------------------------------- one click
def test_one_click_opens_a_planner_full_of_work(start_demo, sql):
    guest = start_demo(timezone="Asia/Tokyo")
    user = sql.one("SELECT * FROM users WHERE id = %s", guest.user_id)
    assert user["is_demo"] and re.fullmatch(r"demo-[0-9a-f]{32}", user["username"]) and user["email"] == user["username"] + "@demo.invalid"
    assert (user["password_set"], user["email_verified"], user["onboarding_completed"], user["timezone"]) == (False, False, True, "Asia/Tokyo")
    assert not re.search(r"scrypt|pbkdf2", user["password_hash"]) and len(user["password_hash"]) > 60

    page = guest.raw.get("/planner").get_data(as_text=True)
    assert "Research paper: first draft" in page and "Titration lab: analyze the data" in page
    view = guest.get("/planner/view").get_json()
    assert len([t for t in view["tasks"] if not t["completed"]]) > 15 and len([t for t in view["tasks"] if t["completed"]]) > 30
    assert len(guest.get("/api/rules").get_json()["rules"]) == 3
    analytics = guest.get("/api/analytics/summary?range=30d").get_json()
    assert analytics["kpis"]["focus"]["minutes"] > 1000 and analytics["energy"]["ready"] and len(analytics["courses"]) >= 4
    assert guest.get("/api/risk/summary").get_json()["deadlines"]
    assert sql.scalar("SELECT count(*) FROM focus_sessions WHERE user_id = %s AND is_sample", guest.user_id) > 50
    assert sql.scalar("SELECT count(*) FROM events WHERE user_id = %s AND is_sample AND start_time > now()::text", guest.user_id) > 20


def test_what_the_sample_data_says_about_itself_fits_the_demo(guest, sql):
    said = sql("""SELECT DISTINCT notes AS said FROM planner_tasks WHERE user_id = %s UNION SELECT DISTINCT description FROM events
                   WHERE user_id = %s AND description LIKE 'Sample%%'""", guest.user_id, guest.user_id)
    assert said == [{"said": demo.NOTE}]
    assert 'id="sampleBar"' not in guest.raw.get("/dashboard").get_data(as_text=True)          # that would offer to clear it


@pytest.mark.parametrize("page", PAGES)
def test_the_banner_is_on_every_page_for_guests_and_for_nobody_else(guest, client, page):
    def text(c):
        return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", c.raw.get(page).get_data(as_text=True)))
    html = guest.raw.get(page).get_data(as_text=True)
    bar = re.search(r'<div class="demo-bar".*?</form>', html, re.S)[0]
    assert BANNER in text(guest) and 'href="/signup"' in bar and 'action="/demo/exit" method="POST"' in bar and "Exit Demo" in bar
    assert 'id="spvb"' not in html                                                              # no "Confirm your email"
    assert "Demo Mode" not in text(client) and "demo-bar" not in client.raw.get(page).get_data(as_text=True)


def test_guests_are_not_shown_what_they_cannot_use(guest, client):
    theirs, mine = guest.raw.get("/settings").get_data(as_text=True), client.raw.get("/settings").get_data(as_text=True)
    assert "is-demo" in theirs and "Signed in as" not in theirs and "@demo.invalid</strong>" not in theirs
    assert "settings-page is-demo" not in mine and "Signed in as" in mine
    hidden = re.findall(r'(?:data-row|id)="([a-z_]+)"[^>]*data-own-account', theirs)
    assert set(hidden) == {"username", "email", "member_since", "integrations", "security"}
    assert 'data-demo="true"' in guest.raw.get("/calendar").get_data(as_text=True)
    assert 'data-demo="false"' in client.raw.get("/calendar").get_data(as_text=True)


@pytest.mark.parametrize("sent, zone", [("Europe/Berlin", "Europe/Berlin"), ("", "UTC"), ("Mars/Base", "UTC"), ("x" * 5000, "UTC")])
def test_the_week_starts_in_the_visitors_time_zone(start_demo, sql, monkeypatch, sent, zone):
    monkeypatch.setattr(sample_seeder, "seed_sample_week", lambda *_args, conn, **_kw: conn.commit())
    assert sql.scalar("SELECT timezone FROM users WHERE id = %s", start_demo(timezone=sent).user_id) == zone


def test_a_script_gets_json(visitor, demos):
    before, press = demos(), visitor("203.0.113.1")
    assert press(script=True).get_json() == {"success": True, "redirect": "/planner"} and demos() == before + 1
    assert press("/demo/exit", script=True).get_json() == {"success": True, "redirect": "/"} and demos() == before


def test_another_click_goes_on_with_the_same_demo(guest, demos):
    before = demos()
    guest.post("/planner/add", json={"title": "Mine"})
    for page in "/", "/login":
        html = guest.raw.get(page).get_data(as_text=True)
        assert "Back to your demo" in html and "Try Live Demo" not in html
    r = guest.raw.post("/demo", data={"csrf_token": guest.csrf})
    assert r.headers["Location"] == "/planner" and demos() == before and "Mine" in guest.raw.get("/planner").get_data(as_text=True)


def test_a_student_who_presses_it_stays_in_their_own_account(student, everything, demos):
    a, _ids = student
    before, guests = everything(a.user_id), demos()
    assert a.raw.post("/demo", data={"csrf_token": a.csrf}).headers["Location"] == "/planner"
    assert a.raw.post("/demo/exit", data={"csrf_token": a.csrf}).headers["Location"] == "/"
    assert a.raw.get("/").headers["Location"] == "/dashboard" and a.get("/api/settings").get_json()["settings"]["email"] == a.email
    assert everything(a.user_id) == before and demos() == guests


def test_opening_an_address_makes_no_account_and_neither_does_a_form_from_elsewhere(anon, demos):
    before = demos()
    assert anon.get("/demo").headers["Location"] == "/login"
    assert anon.get("/demo/exit").status_code == 405
    r = anon.post("/demo", data={"csrf_token": "forged"})
    assert r.headers["Location"] == "/login" and "Your form expired. Please try again." in anon.get("/login").get_data(as_text=True)
    assert demos() == before


def test_a_page_from_the_back_button_leads_into_the_running_demo(guest):
    """Its form still has the token from before the demo."""
    r = guest.raw.post("/demo", data={"csrf_token": "of the landing page an hour ago"})
    assert (r.status_code, r.headers["Location"]) == (302, "/planner")
    with guest.raw.session_transaction() as session:
        assert "_flashes" not in session


@pytest.mark.allows_500
def test_if_the_demo_cannot_be_filled_there_is_none(visitor, demos, monkeypatch):
    def full_disk(*_args, **_kw):
        raise psycopg.errors.DiskFull("could not extend file")
    before, press = demos(), visitor("203.0.113.2")
    monkeypatch.setattr(sample_seeder, "seed_sample_week", full_disk)
    assert press().status_code == 500 and demos() == before
    assert press.browser.get("/planner").headers["Location"] == "/login"


def test_the_operator_can_switch_it_off(app, guest, visitor, monkeypatch, demos, sql):
    assert "Try Live Demo (No Sign-Up)" in visitor("203.0.113.3").browser.get("/").get_data(as_text=True)
    monkeypatch.setenv("DEMO_MODE", "0")
    press = visitor("203.0.113.3")
    for page in "/", "/login":
        html = press.browser.get(page).get_data(as_text=True)
        assert 'action="/demo"' not in html and "Try Live Demo" not in html
    assert press().status_code == 404 and press.browser.get("/demo").status_code == 404
    assert demos() > 0                                                                          # the restart after that ends them
    assert app.test_cli_runner().invoke(args=["init-db"]).exit_code == 0
    assert demos() == 0 and guest.get("/api/settings").status_code == 401


# --------------------------------------------------------------------------- nothing reaches a student
def endpoints(app):
    return {rule.endpoint for rule in app.url_map.iter_rules()}


def test_every_address_of_the_app_is_open_or_closed_to_guests_on_purpose(app):
    known = {name for endpoint in endpoints(app) for name in (endpoint, endpoint.rpartition(".")[0])}
    assert demo.PUBLIC | demo.OPEN <= known                                                     # no name that has gone
    is_open = {e for e in endpoints(app) if {e, e.rpartition(".")[0]} & (demo.PUBLIC | demo.OPEN)}
    assert endpoints(app) - is_open == CLOSED


def test_what_is_closed_says_so_and_does_nothing(app, guest, everything):
    before = everything(guest.user_id)
    for rule in app.url_map.iter_rules():
        for method in rule.methods - {"HEAD", "OPTIONS"} if rule.endpoint in CLOSED else ():
            url = re.sub(r"<[^>]+>", "1", rule.rule)
            r = guest.raw.open(url, method=method, json={"confirmation": "DELETE"}, headers=guest._headers({}))
            assert (r.status_code, r.get_json()["code"]) == (403, "NOT_IN_DEMO"), (method, url)
            assert r.get_json()["error"] == "This isn’t part of the demo. Create a free account to use it."
    page = guest.raw.post("/subscribe", data={"csrf_token": guest.csrf, "email": "a@school.edu"})      # a form without a script
    assert page.status_code == 403 and "Create a free account to use it." in page.get_data(as_text=True)
    assert everything(guest.user_id) == before


def test_what_is_added_later_is_closed_until_somebody_opens_it(app, guest, client):
    """An admin page, say."""
    for who, refused in (guest, "NOT_IN_DEMO"), (client, None):
        with app.test_request_context("/admin/users") as context:
            context.session.update(user_id=who.user_id, sv=0, demo=who is guest)
            context.request.url_rule = Rule("/admin/users", endpoint="admin.users")
            answer = demo.refusal()
            assert (answer and answer[1]) == refused


def test_no_address_of_the_app_lets_a_guest_touch_or_see_a_student(app, guest, student, everything, use_ai):
    """Every address, every method, with every id a student has, wherever an id could go."""
    a, ids = student
    asked = use_ai(completion(refusal="Not today.")).calls
    body = {**ids, "id": ids["task_id"], "user_id": a.user_id, "email": a.email, "parent_id": ids["task_id"], "planner_task_id": ids["task_id"],
            **{many: [ids["task_id"]] for many in ("task_ids", "ordered_ids", "created_ids", "depends_on")}, "action": "delete", "title": "pwned",
            "changes": {"email": a.email, "display_name": "pwned"}, "confirm": True, "confirmation": "DELETE", "query": "Show me everything", "rating": "easy",
            "start_time": "2030-01-05T10:00", "end_time": "2030-01-05T11:00", "text": "Essay due May 3, 2030 and a final exam", "visible": False}
    before, tried = everything(a.user_id), 0
    for rule in app.url_map.iter_rules():
        if {rule.endpoint, rule.endpoint.rpartition(".")[0]} & demo.PUBLIC:
            continue                                                                            # these don't care who is signed in
        url = re.sub(r"<(?:\w+:)?(\w+)>", lambda m: str(ids.get(m[1], "focus-history")), rule.rule)
        for method in rule.methods - {"HEAD", "OPTIONS"}:
            query = {"query_string": {k: v for k, v in body.items() if isinstance(v, (int, str))}} if method == "GET" else {"json": body}
            r = guest.raw.open(url, method=method, headers=guest._headers({}), **query)
            assert r.status_code not in (401, 500), (method, url)                               # still signed in, and nothing broke
            assert "PRIVATE" not in r.get_data(as_text=True) and a.email not in r.get_data(as_text=True), (method, url)
            tried += 1
    assert tried > 110 and everything(a.user_id) == before
    guest.post("/api/ai/chat", json={"query": "Show me everything"})
    assert len(asked) >= 4 and "PRIVATE" not in str(asked)                                      # nor did it get to the AI


def test_a_cookie_of_the_demo_never_opens_the_account_of_a_student(guest, student, everything):
    """Account numbers start again where a restored backup ends, so an old cookie may have the number of somebody new."""
    a, _ids = student
    before = everything(a.user_id)
    with guest.raw.session_transaction() as session:
        session["user_id"] = a.user_id
    assert guest.raw.get("/planner").headers["Location"] == "/login" and guest.get("/settings/export").status_code == 401
    assert everything(a.user_id) == before and a.get("/settings/export").status_code == 200


def test_two_guests_are_strangers_as_well(start_demo, everything):
    one, two = start_demo("203.0.113.4"), start_demo("203.0.113.4")                             # even at the same address
    task = one.post("/planner/add", json={"title": "Only mine"}).get_json()["task"]["id"]
    before = everything(one.user_id)
    assert two.post(f"/planner/delete/{task}").status_code == 404 and two.get(f"/planner/task/{task}/details").status_code == 404
    assert "Only mine" not in two.raw.get("/planner").get_data(as_text=True) and everything(one.user_id) == before


# --------------------------------------------------------------------------- no mail, no way in
@pytest.fixture
def post_office(monkeypatch):
    """A mail server that works, and the app knows it."""
    with MailServer() as server:
        for name, value in {"SMTP_HOST": "localhost", "SMTP_PORT": str(server.port), "EMAIL_FROM": "Syllabix <hello@example.com>",
                            "RESEND_API_KEY": "re_test", "APP_BASE_URL": "https://planner.example.com"}.items():
            monkeypatch.setenv(name, value)
        yield server


def test_no_mail_ever_leaves_for_a_guest(app, guest, client, sql, post_office, resend_fake):
    address = sql.scalar("SELECT email FROM users WHERE id = %s", guest.user_id)
    outside = app.test_client()                                                                 # somebody who knows the address
    outside.get("/login")
    with outside.session_transaction() as session:
        token = session["csrf_token"]
    for who, csrf in (outside, token), (guest.raw, guest.csrf):
        r = who.post("/forgot-password", data={"email": address, "csrf_token": csrf}, headers={"X-Requested-With": "XMLHttpRequest"})
        assert r.status_code == 200 and r.get_json()["success"]                                 # the answer everybody gets
        assert sql.scalar("SELECT count(*) FROM password_reset_tokens WHERE user_id = %s", guest.user_id) == 0
    with app.test_request_context():
        assert not email_service.send_password_reset_email(address, "token")
        assert not email_service.send_welcome_and_verification_email(address.upper())
        assert not email_service.send_newsletter_welcome_email(address)
        assert not email_service.sync_newsletter_contact(address, subscribed=True) and not email_service.remove_newsletter_contact(address)
    assert post_office.commands == [] and (resend_fake.contacts, resend_fake.updates, resend_fake.removed) == ([], [], [])     # not even a hello

    student = sql.scalar("SELECT email FROM users WHERE id = %s", client.user_id)               # and a student does get mail
    outside.post("/forgot-password", data={"email": student, "csrf_token": token}, headers={"X-Requested-With": "XMLHttpRequest"})
    assert [mail.message["To"] for mail in post_office.mails] == [student]


def test_a_guest_cannot_make_the_site_write_to_anybody(guest, client, sql, post_office, resend_fake):
    student = sql.scalar("SELECT email FROM users WHERE id = %s", client.user_id)
    for email in student, "stranger@school.edu":
        for changes in {"email": email}, {"email": email, "theme": "glass"}:
            r = guest.post("/api/settings", json={"changes": changes})
            assert r.status_code == 400 and r.get_json()["fields"] == {"email": "The demo has no email address. Create a free account to use yours."}
        for path in "/api/newsletter", "/subscribe", "/resend-verification":
            assert guest.post(path, json={"email": email}).status_code == 403
    assert post_office.commands == [] and resend_fake.contacts == []
    assert sql.one("SELECT email LIKE '%%@demo.invalid' AS same, preferences FROM users WHERE id = %s", guest.user_id) == {"same": True, "preferences": {}}
    assert sql.scalar("SELECT newsletter_subscribed FROM users WHERE id = %s", client.user_id) is False
    assert guest.post("/api/settings", json={"changes": {"theme": "glass", "display_name": "Ada"}}).status_code == 200      # but this is theirs


def test_nobody_can_sign_in_as_a_guest(guest, visitor, sql):
    user = sql.one("SELECT username, email, password_hash FROM users WHERE id = %s", guest.user_id)
    press = visitor("203.0.113.5")
    for name in user["username"], user["email"], user["email"].upper():
        for password in "", "Guest", user["password_hash"], user["username"]:
            assert press("/login", email=name, password=password).status_code == 401
        sql("DELETE FROM auth_throttle WHERE bucket LIKE 'login%'")
    sql("UPDATE users SET password_hash = %s WHERE id = %s", appmod.generate_password_hash("Str0ng-Passw0rd!"), guest.user_id)      # not even with one
    assert press("/login", email=user["email"], password="Str0ng-Passw0rd!").status_code == 401


@pytest.mark.parametrize("change", ["email = 'ada@school.edu'", "email = NULL", "email = 'x@demo.invalid.evil.example'", "password_set = TRUE", "google_sub = 'g-1'"])
def test_the_database_itself_keeps_guests_and_students_apart(guest, client, sql, change):
    """Should a bug ever try: a guest gets no way in or address, and a student can't be marked for the cleanup."""
    with pytest.raises(psycopg.errors.CheckViolation, match="users_demo_check"):
        sql(f"UPDATE users SET {change} WHERE id = {guest.user_id}")
    with pytest.raises(psycopg.errors.CheckViolation, match="users_demo_check"):
        sql(f"UPDATE users SET is_demo = TRUE WHERE id = {client.user_id}")


# --------------------------------------------------------------------------- limits
def test_the_same_address_cannot_start_one_demo_after_another(visitor, demos, sql, monkeypatch):
    monkeypatch.setattr(sample_seeder, "seed_sample_week", lambda *_args, conn, **_kw: conn.commit())      # the limit comes before the work
    before, (a_minute, an_hour, a_day) = demos(), (most for most, _seconds in demo.STARTS)

    def time_passes(minutes):
        sql(f"UPDATE auth_throttle SET created_at = created_at - interval '{minutes} minutes' WHERE bucket LIKE 'demo/%'")

    def many(times, place="203.0.113.6"):
        sql("DELETE FROM auth_throttle WHERE bucket LIKE 'demos/%'")
        return [visitor(place)().status_code for _ in range(times)]
    assert many(a_minute) == [302] * a_minute
    refused = visitor("203.0.113.6")()
    page = refused.get_data(as_text=True)
    assert refused.status_code == 429 and 0 < int(refused.headers["Retry-After"]) <= 61
    assert "The demo is in great demand right now. Please try again in" in page and "Try Live Demo (No Sign-Up)" in page
    assert demos() == before + a_minute
    assert visitor("203.0.113.6")(script=True).get_json()["code"] == "RATE_LIMITED"
    assert many(1, "203.0.113.66") == [302]                                                     # the neighbours don't have to wait
    for _ in range(an_hour // a_minute - 1):
        time_passes(2)
        assert many(a_minute) == [302] * a_minute
    time_passes(2)
    assert many(2) == [429, 429]                                                                # that was an hour's worth
    sql("UPDATE auth_throttle SET created_at = created_at - interval '1 hour' WHERE bucket LIKE 'demo/%'")
    for _ in range((a_day - an_hour) // a_minute):
        assert many(a_minute) == [302] * a_minute
        time_passes(2)
    time_passes(61)
    assert many(1) == [429] and demos() == before + a_day + 1


def test_a_network_of_ipv6_addresses_is_one_place(visitor, monkeypatch):
    monkeypatch.setattr(sample_seeder, "seed_sample_week", lambda *_args, conn, **_kw: conn.commit())
    monkeypatch.setattr(demo, "STARTS", ((2, 60),))
    assert [visitor(f"2001:db8:1:1::{n}")().status_code for n in range(1, 4)] == [302, 302, 429]
    assert visitor("2001:db8:1:2::1")().status_code == 302


@pytest.mark.parametrize("window", [seconds for _most, seconds in demo.ALL_STARTS])
def test_all_places_together_cannot_flood_the_database_either(app, visitor, demos, sql, window):
    most = dict((seconds, most) for most, seconds in demo.ALL_STARTS)[window]
    with app.app_context():
        everybody = throttle._digest("everybody")
    sql("DELETE FROM auth_throttle WHERE bucket LIKE 'demos/%'")
    sql("INSERT INTO auth_throttle (bucket, key, created_at) SELECT %s, %s, now() AT TIME ZONE 'UTC' FROM generate_series(1, %s)",
        f"demos/{window}", everybody, most - 1)
    before = demos()
    assert [visitor(place)().status_code for place in ("203.0.113.8", "203.0.113.9")] == [302, 429] and demos() == before + 1


def test_a_guest_cannot_fill_the_database_but_can_still_sign_up(app, guest, visitor, sql, client):
    place = guest.raw.environ_base["HTTP_X_FORWARDED_FOR"]
    with app.app_context():
        key = throttle._digest(place)
    most, _day = demo.CHANGES
    sql("INSERT INTO auth_throttle (bucket, key, created_at) SELECT 'demo/changes', %s, now() AT TIME ZONE 'UTC' FROM generate_series(1, %s)", key, most - 1)
    assert guest.post("/planner/add", json={"title": "The last one"}).status_code == 201
    r = guest.post("/planner/add", json={"title": "One too many"})
    assert (r.status_code, r.get_json()["code"]) == (429, "RATE_LIMITED") and "Create a free account to go on." in r.get_json()["error"]
    assert guest.raw.post("/planner/add", data={"csrf_token": guest.csrf, "title": "x"}).status_code == 429
    assert guest.get("/planner/view").status_code == 200                                        # looking is free
    client.raw.environ_base["HTTP_X_FORWARDED_FOR"] = place
    assert client.post("/planner/add", json={"title": "A student at the same school"}).status_code == 201
    assert guest.raw.get("/signup").status_code == 200 and guest.raw.post("/demo/exit", data={"csrf_token": guest.csrf}).status_code == 302


def test_a_new_demo_brings_no_new_allowance(start_demo, sql):
    """Neither for feedback nor for work that keeps a processor busy."""
    here, elsewhere = "203.0.113.10", start_demo("203.0.113.11")
    messages, _hour = feedback.LIMITS[0]
    wrote = start_demo(here)
    assert [wrote.post("/api/feedback", json={"message": f"Hello {n}"}).status_code for n in range(messages)] == [201] * messages
    again = start_demo(here)
    assert again.post("/api/feedback", json={"message": "Hello again"}).status_code == 429
    assert elsewhere.post("/api/feedback", json={"message": "Hello from elsewhere"}).status_code == 201

    broken = {"lisp_code": "(defrule ok :hard (task) t)"}
    tries = [guest.post("/api/rules/dry-run", json=broken).status_code for guest in [wrote] * 3 + [again] * 4]
    assert tries == [200] * 6 + [429]


def test_what_a_guest_writes_to_us_outlives_the_demo(guest, sql):
    assert guest.post("/api/feedback", json={"message": "Found it on the landing page", "route": "/planner"}).status_code == 201
    row = sql.one("SELECT user_id, message, route FROM user_feedback ORDER BY id DESC LIMIT 1")
    assert row == {"user_id": None, "message": "Found it on the landing page", "route": "/planner"}
    guest.raw.post("/demo/exit", data={"csrf_token": guest.csrf})
    assert sql.scalar("SELECT count(*) FROM user_feedback WHERE message = 'Found it on the landing page'") == 1


@pytest.fixture
def cheap_ai(use_ai):
    return use_ai(completion(parsed=ai.TerraReply(message="ok", suggested_actions=[], proposed_schedule=[], proposed_tasks=None)))


def test_guests_have_a_small_share_of_the_ai_budget(start_demo, client, cheap_ai, monkeypatch, sql):
    monkeypatch.setattr(ai, "GUEST_REQUESTS", 2)
    monkeypatch.setattr(ai, "ALL_GUEST_REQUESTS", 3)
    sql("DELETE FROM auth_throttle WHERE bucket LIKE 'ai/%'")

    def ask(who):
        r = who.post("/api/ai/chat", json={"query": "Plan my week"})
        return r.status_code if r.status_code == 200 else r.get_json()["error"]
    used_up = "The demo's AI requests for today are used up. A free account has its own."
    one, two, elsewhere = start_demo("203.0.113.12"), start_demo("203.0.113.12"), start_demo("203.0.113.13")
    assert [ask(one), ask(two), ask(two), ask(one)] == [200, 200, used_up, used_up]             # one place, however many demos
    assert [ask(elsewhere), ask(elsewhere)] == [200, used_up]                                   # and that is all for everybody
    assert len(cheap_ai.calls) == 3 and ask(client) == 200
    assert one.get("/api/settings/usage").get_json()["ai_daily_limit"] == 2 and client.get("/api/settings/usage").get_json()["ai_daily_limit"] == 50
    sql("DELETE FROM auth_throttle WHERE bucket LIKE 'ai/%'")


def test_guests_cannot_keep_the_server_busy_with_files(guest, client, cheap_ai, monkeypatch):
    from io import BytesIO
    monkeypatch.setattr(intelligence, "GUEST_FILES_PER_MINUTE", 2)

    def upload(who):
        return who.raw.post("/api/intelligence/ingest", data={"file": (BytesIO(b"%PDF-1.4 nothing"), "a.pdf")}, headers=who._headers({})).status_code
    assert [upload(guest) for _ in range(3)] == [400, 400, 429]                                 # unreadable; then not even read
    assert [upload(client) for _ in range(3)] == [400] * 3


# --------------------------------------------------------------------------- leaving
def test_exit_deletes_everything_and_ends_the_session(guest, client, start_demo, everything, sql):
    guest.post("/planner/add", json={"title": "Mine"})
    guest.post("/api/ai/threads", json={"title": "Talk"})
    other = start_demo()
    student, another = everything(client.user_id), everything(other.user_id)
    r = guest.raw.post("/demo/exit", data={"csrf_token": guest.csrf})
    assert (r.status_code, r.headers["Location"]) == (302, "/")
    with guest.raw.session_transaction() as session:
        assert not {"user_id", "username", "demo"} & set(session)
    assert everything(guest.user_id) == json.dumps({"users": []}) and guest.raw.get("/planner").headers["Location"] == "/login"
    home = guest.raw.get("/").get_data(as_text=True)
    assert "Try Live Demo (No Sign-Up)" in home and "The demo has ended" not in home            # they know
    assert everything(client.user_id) == student and everything(other.user_id) == another


def test_nothing_can_stay_behind_or_hold_an_account_back(sql):
    """A new table that refers to accounts without ON DELETE CASCADE would stop Exit Demo and every cleanup."""
    assert sql("SELECT conrelid::regclass::text FROM pg_constraint WHERE contype = 'f' AND confrelid = 'users'::regclass AND confdeltype <> 'c'") == []


def test_logging_out_is_leaving_too(guest, sql):
    assert guest.raw.post("/logout", data={"csrf_token": guest.csrf}).headers["Location"] == "/login"
    assert sql("SELECT 1 FROM users WHERE id = %s", guest.user_id) == []


def test_a_guest_can_sign_up_and_starts_fresh(guest, sql, post_office):
    page = guest.raw.get("/signup").get_data(as_text=True)
    assert "Create your account" in page and "You start with a fresh planner; the demo stays behind." in page
    guest.post("/planner/add", json={"title": "Typed in the demo"})
    fields = {"email": "Grace@School.edu", "password": "Str0ng-Passw0rd!", "csrf_token": guest.csrf}
    assert guest.raw.post("/signup", data={**fields, "password": "short"}).status_code == 400 and guest.get("/api/settings").status_code == 200
    assert guest.raw.post("/signup", data=fields).headers["Location"] == "/dashboard"
    user = sql.one("SELECT * FROM users WHERE email = 'grace@school.edu'")
    assert (user["is_demo"], user["password_set"], user["has_sample_data"], user["onboarding_completed"]) == (False, True, False, False)
    assert guest.get("/api/settings").get_json()["settings"]["email"] == "grace@school.edu"
    assert guest.get("/planner/view").get_json()["tasks"] == [] and sql("SELECT 1 FROM users WHERE id = %s", guest.user_id) == []
    assert "Demo Mode" not in guest.raw.get("/planner").get_data(as_text=True)
    assert [mail.message["To"] for mail in post_office.mails] == ["grace@school.edu"]           # theirs, now that they have an account


def test_a_guest_with_an_account_can_log_in(guest, make_user, sql):
    password = appmod.generate_password_hash("Str0ng-Passw0rd!")
    student = make_user(email="alan@school.edu", password_hash=password)
    assert "Welcome back" in guest.raw.get("/login").get_data(as_text=True)
    form = {"email": "alan@school.edu", "csrf_token": guest.csrf}
    assert guest.raw.post("/login", data={**form, "password": "wrong"}).status_code == 401 and guest.get("/planner/view").status_code == 200
    assert guest.raw.post("/login", data={**form, "password": "Str0ng-Passw0rd!"}).headers["Location"] == "/dashboard"
    with guest.raw.session_transaction() as session:
        assert session["user_id"] == student and session.permanent and "demo" not in session
    assert sql("SELECT 1 FROM users WHERE id = %s", guest.user_id) == []


def test_a_guest_who_forgot_the_password_of_their_own_account(guest, client, sql, post_office):
    """The mail is for the student, so it doesn't come out of a demo: that ends first."""
    address = sql.scalar("SELECT email FROM users WHERE id = %s", client.user_id)
    assert guest.raw.get("/forgot-password").status_code == 200
    assert guest.raw.post("/forgot-password", data={"email": "no address", "csrf_token": guest.csrf}).status_code == 400
    assert guest.get("/planner/view").status_code == 200                                        # nothing has been asked for yet
    assert guest.raw.post("/forgot-password", data={"email": address, "csrf_token": guest.csrf}).status_code == 200
    assert [mail.message["To"] for mail in post_office.mails] == [address] and sql("SELECT 1 FROM users WHERE id = %s", guest.user_id) == []


def test_google_sign_in_is_open_to_guests(guest, monkeypatch):
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "secret")
    assert guest.raw.get("/auth/google").headers["Location"].startswith("https://accounts.google.com/")
    assert guest.get("/api/calendar/google/connect").status_code == 403                         # their calendar is something else


# --------------------------------------------------------------------------- after a day
def older(sql, who, hours):
    sql("UPDATE users SET created_at = (now() AT TIME ZONE 'UTC') - %s * interval '1 minute' WHERE id = %s", int(hours * 60), who.user_id)


def test_after_a_day_the_demo_is_over(guest, sql, client):
    older(sql, guest, auth.DEMO_HOURS - 0.1)
    assert guest.get("/planner/view").status_code == 200
    older(sql, guest, auth.DEMO_HOURS + 0.1)
    older(sql, client, auth.DEMO_HOURS * 1000)
    assert guest.get("/planner/view").status_code == 401 and guest.raw.get("/planner").headers["Location"] == "/login"
    assert "The demo has ended. Start it again, or create a free account." in guest.raw.get("/login").get_data(as_text=True)
    assert client.get("/planner/view").status_code == 200


@pytest.mark.parametrize("page", ["/", "/about"])
def test_who_comes_back_to_the_landing_page_can_simply_start_again(guest, sql, page):
    older(sql, guest, 25)
    html = guest.raw.get(page).get_data(as_text=True)
    assert "The demo has ended" not in html                                                     # these show messages beside the newsletter
    assert page != "/" or "Try Live Demo (No Sign-Up)" in html


def test_the_session_of_a_guest_ends_with_the_browser(guest, client):
    with guest.raw.session_transaction() as session:
        assert not session.permanent
    assert "expires" not in guest.raw.get("/planner").headers.get("Set-Cookie", "").lower()


def test_the_cleanup_takes_what_is_over_and_nothing_else(start_demo, client, student, everything, sql, monkeypatch):
    monkeypatch.setattr(demo, "BATCH", 2)
    demo.cleanup_demo_users(0)
    over, active = [start_demo() for _ in range(5)], [start_demo(), start_demo()]
    for guest in over:
        guest.post("/planner/add", json={"title": "Old"})
        older(sql, guest, auth.DEMO_HOURS + 0.1)
    older(sql, active[0], auth.DEMO_HOURS - 0.1)
    older(sql, client, auth.DEMO_HOURS * 1000)                                                  # a student of many years, and one of today
    stay = [client.user_id, student[0].user_id, *(guest.user_id for guest in active)]
    before = [everything(user_id) for user_id in stay]
    assert all('"username"' in rows for rows in before) and "PRIVATE" in before[1]              # the cleanup above hasn't taken them already
    accounts = sql.scalar("SELECT count(*) FROM users")
    assert demo.cleanup_demo_users() == 5 and demo.cleanup_demo_users() == 0                    # and again: nothing more
    assert [everything(user_id) for user_id in stay] == before and sql.scalar("SELECT count(*) FROM users") == accounts - 5
    assert {everything(guest.user_id) for guest in over} == {json.dumps({"users": []})}
    assert all(guest.get("/planner/view").status_code == 200 for guest in active)
    assert demo.cleanup_demo_users(max_age_hours=23) == 1 and demo.cleanup_demo_users(max_age_hours=0) == 1


def test_a_cleanup_never_waits_for_a_guest_who_is_busy(start_demo, sql):
    demo.cleanup_demo_users(0)
    busy, gone = start_demo(), start_demo()
    with db.get_pool().connection() as conn:
        conn.execute("SELECT 1 FROM users WHERE id = %s FOR UPDATE", (busy.user_id,))
        assert demo.cleanup_demo_users(0) == 1 and sql("SELECT id FROM users WHERE is_demo") == [{"id": busy.user_id}]
        conn.rollback()
    assert demo.cleanup_demo_users(0) == 1 and sql("SELECT 1 FROM users WHERE id = %s", gone.user_id) == []


def test_whoever_starts_a_demo_tidies_up_a_little(start_demo, sql, monkeypatch):
    monkeypatch.setattr(demo, "BATCH", 2)
    demo.cleanup_demo_users(0)
    for guest in [start_demo() for _ in range(5)]:
        older(sql, guest, 25)
    start_demo()
    assert sql.scalar("SELECT count(*) FROM users WHERE is_demo") == 4                          # a batch, so that nobody waits long


def test_a_batch_is_chosen_once(statements):
    """An InitPlan runs a single time. In a join, which PostgreSQL makes of ``id IN (SELECT ...)``, it may choose two accounts for every
    row of the table: whether it does depends on the statistics, so a test that counts would only fail now and then."""
    with db.get_pool().connection() as conn:
        demo._delete_some(conn, 24)
        delete = next(statement for statement in statements if statement.startswith("DELETE FROM users"))
        plan = [row["QUERY PLAN"] for row in conn.execute("EXPLAIN " + delete, (24, 2)).fetchall()]
    assert any("InitPlan" in line for line in plan) and not any("Join" in line or "Nested Loop" in line for line in plan), plan


def test_the_command_for_cron(app, start_demo, sql):
    def run(*args):
        result = app.test_cli_runner().invoke(args=["cleanup-demo", *args])
        return result.exit_code, result.output.strip()
    run("--max-age-hours", "0")
    old, new = start_demo(), start_demo()
    older(sql, old, 25)
    assert run() == (0, "Deleted demo accounts: 1") and run() == (0, "Deleted demo accounts: 0")
    assert run("--max-age-hours", "-1")[0] == 2 and new.get("/planner/view").status_code == 200
    assert run("--max-age-hours", "0") == (0, "Deleted demo accounts: 1")


def test_the_server_tidies_up_when_it_starts_and_starts_anyway_if_that_fails(app, start_demo, sql, monkeypatch, caplog):
    old, new = start_demo(), start_demo()
    older(sql, old, 25)
    assert app.test_cli_runner().invoke(args=["init-db"]).exit_code == 0
    assert sql("SELECT 1 FROM users WHERE id = %s", old.user_id) == [] and new.get("/planner/view").status_code == 200

    def broken(_hours):
        raise psycopg.errors.QueryCanceled("canceling statement due to statement timeout")
    monkeypatch.setattr(demo, "cleanup_demo_users", broken)
    result = app.test_cli_runner().invoke(args=["init-db"])
    assert result.exit_code == 0 and "schema initialized" in result.output and "Old demo accounts stay for now" in caplog.text


def test_guests_do_not_count_as_new_students(guest, sql):
    assert guest.post("/planner/add", json={"title": "Essay"}).status_code == 201
    assert guest.post("/api/rules", json={"lisp_code": "(defrule mine :soft (task) 0)"}).status_code in (200, 201)
    assert sql("SELECT endpoint FROM ai_request_metrics WHERE user_id = %s AND endpoint LIKE 'milestone:%%'", guest.user_id) == []

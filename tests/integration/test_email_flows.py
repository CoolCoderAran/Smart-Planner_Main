"""The mail engine (backend/email_service.py) with Resend stubbed in-process: signed tokens
(purpose-separated, expiring), the graceful fallback when Resend isn't configured (dev links
logged, never in production), the newsletter welcome + RFC 8058 one-click unsubscribe, delivery
off the request thread (proved with a held send, not timing), and the verify banner. Ported from
the never-run backend/mail_engine_smoke.py."""
import logging
import re
import threading
import uuid

import pytest
import resend
from flask import render_template_string, session
from werkzeug.security import generate_password_hash

import email_service
import password_reset

PW = "Str0ng-Passw0rd!"
BASE = "https://app.example.com"


@pytest.fixture(autouse=True)
def mail(monkeypatch, resend_fake, sql, caplog):
    caplog.set_level(logging.DEBUG, logger="syllabix.email")
    monkeypatch.setattr(email_service, "_warned_unconfigured", False)
    monkeypatch.setenv("EMAIL_SEND_SYNC", "1")
    monkeypatch.setenv("APP_BASE_URL", BASE)
    sql("DELETE FROM auth_throttle")
    yield resend_fake
    email_service.wait_for_pending(10)


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setenv("RESEND_API_KEY", "re_test")
    monkeypatch.setenv("RESEND_FROM_EMAIL", "Syllabix <hi@example.com>")


@pytest.fixture
def unconfigured(monkeypatch):
    for key in ("RESEND_API_KEY", "RESEND_FROM_EMAIL", "RESEND_FROM", "RENDER", "FLASK_ENV"):
        monkeypatch.delenv(key, raising=False)


def unique(local="user"):
    return f"{local}@{uuid.uuid4().hex[:8]}.edu"


def fresh(app):
    c = app.test_client()
    c.get("/signup")
    return c


def token(c):
    with c.session_transaction() as s:
        return s["csrf_token"]


def post(c, path, data=None, ajax=True, ip="9.9.9.9"):
    headers = {"X-CSRF-Token": token(c), "X-Forwarded-For": ip}
    if ajax:
        headers["X-Requested-With"] = "XMLHttpRequest"
    return c.post(path, data=data or {}, headers=headers)


def last_link(mail, path):
    m = re.search(r"https://app\.example\.com/" + path + r"/([\w\-\.]+)", mail.emails[-1]["html"])
    return m.group(1) if m else None


def log_lines(caplog):
    return [r.getMessage() for r in caplog.records if r.name == "syllabix.email"]


# --------------------------------------------------------------------------- tokens
def test_tokens_round_trip_and_are_purpose_separated(app):
    with app.app_context():
        v = email_service.make_verification_token("A@B.com")
        u = email_service.make_unsubscribe_token("A@B.com")
        assert email_service.read_verification_token(v) == ("ok", "a@b.com")
        assert email_service.read_unsubscribe_token(u) == ("ok", "a@b.com")
        forged = v[:-5] + ("B" if v[-5] == "A" else "A") + v[-4:]           # another signature every time ("xx" at the end isn't always)
        assert email_service.read_verification_token(forged)[0] == "invalid"
        assert email_service.read_unsubscribe_token("junk")[0] == "invalid"
        assert email_service.read_unsubscribe_token(v)[0] == "invalid" and email_service.read_verification_token(u)[0] == "invalid"


@pytest.mark.parametrize("content", [{}, {"email": ""}, {"email": 5}, "ada@example.com", ["ada@example.com"], None])
def test_a_link_we_signed_without_an_address_opens_nothing(app, content):
    with app.app_context():
        token = email_service._serializer(email_service.VERIFY_SALT).dumps(content)
        assert email_service.read_verification_token(token) == ("invalid", None)
    assert app.test_client().get(f"/verify-email/{token}").status_code == 400


def test_token_lifetimes(app, monkeypatch):
    assert email_service.VERIFY_MAX_AGE_SECONDS == 48 * 3600
    with app.app_context():
        v = email_service.make_verification_token("a@b.com")
        u = email_service.make_unsubscribe_token("a@b.com")
        monkeypatch.setattr(email_service, "VERIFY_MAX_AGE_SECONDS", -1)                # instead of sleeping
        assert email_service.read_verification_token(v)[0] == "expired"
        assert email_service.read_unsubscribe_token(u)[0] == "ok"                       # never expires


# --------------------------------------------------------------------------- not configured
def test_without_resend_signup_works_and_the_dev_link_is_logged(app, sql, unconfigured, mail, caplog):
    email = unique("dev")
    r = post(fresh(app), "/signup", {"email": email, "password": PW, "newsletter": "true"})
    assert r.status_code == 200 and r.get_json()["success"]
    assert mail.emails == [] and mail.contacts == []
    lines = log_lines(caplog)
    assert any("not configured" in x and "RESEND_API_KEY" in x for x in lines)
    dev = [x for x in lines if "DEV EMAIL" in x and "welcome-verify" in x]
    assert dev and "/verify-email/" in dev[0]
    link = re.search(r"/verify-email/([\w\-\.]+)", dev[0]).group(1)
    assert app.test_client().get(f"/verify-email/{link}").status_code == 200
    assert sql.scalar("SELECT email_verified FROM users WHERE email = %s", email) is True


def test_without_resend_a_reset_request_is_answered_and_its_link_is_not_logged(app, unconfigured, mail, caplog):
    email = unique("dev")
    post(fresh(app), "/signup", {"email": email, "password": PW})
    caplog.clear()
    r = post(fresh(app), "/forgot-password", {"email": email}, ip="1.1.1.9")
    assert r.status_code == 200 and r.get_json()["success"]
    assert mail.emails == [] and "/reset-password/" not in caplog.text


def test_a_missing_sender_is_named_and_nothing_is_sent(app, unconfigured, monkeypatch, mail, caplog):
    monkeypatch.setenv("RESEND_API_KEY", "re_x")
    email = unique("dev")
    post(fresh(app), "/signup", {"email": email, "password": PW})
    caplog.clear()
    monkeypatch.setattr(email_service, "_warned_unconfigured", False)
    post(fresh(app), "/forgot-password", {"email": email}, ip="1.1.1.2")
    assert any("missing RESEND_FROM_EMAIL" in x for x in log_lines(caplog)) and mail.emails == []


def test_in_production_the_reset_link_is_never_logged(app, unconfigured, monkeypatch, caplog):
    email = unique("prod")
    post(fresh(app), "/signup", {"email": email, "password": PW})
    monkeypatch.setenv("RENDER", "1")
    monkeypatch.setattr(email_service, "_warned_unconfigured", False)
    caplog.clear()
    post(fresh(app), "/forgot-password", {"email": email}, ip="2.2.2.2")
    lines = log_lines(caplog)
    assert not any("/reset-password/" in x for x in lines) and any("not configured" in x for x in lines)


# --------------------------------------------------------------------------- newsletter welcome + unsubscribe
def test_newsletter_welcome_and_one_click_unsubscribe(app, sql, configured, mail):
    c = fresh(app)
    email = unique("news")
    r = c.post("/subscribe", data={"email": email.upper(), "csrf_token": token(c)}, headers={"X-Forwarded-For": "8.8.8.1"})
    assert r.status_code == 302 and r.headers["Location"].endswith("/#updates")
    assert len(mail.emails) == 1 and mail.emails[0]["to"] == [email] and "on the list" in mail.emails[0]["subject"]
    headers = mail.emails[0].get("headers", {})
    ulink = last_link(mail, "unsubscribe")
    assert ulink and ulink in headers.get("List-Unsubscribe", "")
    assert headers.get("List-Unsubscribe-Post") == "List-Unsubscribe=One-Click"
    assert f"/unsubscribe/{ulink}" in mail.emails[0]["html"] and f"/unsubscribe/{ulink}" in mail.emails[0]["text"]
    assert mail.contacts and mail.contacts[0]["email"] == email and mail.contacts[0]["unsubscribed"] is False
    mail.clear()
    c.post("/subscribe", data={"email": email, "csrf_token": token(c)}, headers={"X-Forwarded-For": "8.8.8.2"})
    assert mail.emails == []                                                             # no second welcome
    anon = app.test_client()
    r = anon.get(f"/unsubscribe/{ulink}")
    assert r.status_code == 200 and "Unsubscribe?" in r.get_data(as_text=True)          # GET changes nothing
    assert sql.one("SELECT 1 AS x FROM newsletter_subscribers WHERE email = %s", email)
    r = anon.post(f"/unsubscribe/{ulink}")                                               # one click, no CSRF token
    assert r.status_code == 200 and "You’re unsubscribed" in r.get_data(as_text=True)
    assert sql.one("SELECT 1 AS x FROM newsletter_subscribers WHERE email = %s", email) is None
    assert any(u["email"] == email and u["unsubscribed"] is True for u in mail.updates)
    mail.clear()
    c.post("/subscribe", data={"email": email, "csrf_token": token(c)}, headers={"X-Forwarded-For": "8.8.8.5"})
    assert len(mail.emails) == 1                                                         # re-subscribing: a fresh welcome


def test_signup_with_the_newsletter_box_sends_exactly_one_email(app, sql, configured, mail):
    email = unique("nina")
    post(fresh(app), "/signup", {"email": email, "password": PW, "newsletter": "true"}, ip="8.8.8.3")
    assert len(mail.emails) == 1 and "/unsubscribe/" in mail.emails[0]["html"] and "/verify-email/" in mail.emails[0]["html"]
    mail.clear()
    post(fresh(app), "/signup", {"email": unique("omar"), "password": PW}, ip="8.8.8.4")
    assert "/unsubscribe/" not in mail.emails[0]["html"]
    with app.app_context():
        ut = email_service.make_unsubscribe_token(email)
    anon = app.test_client()
    assert sql.scalar("SELECT newsletter_subscribed FROM users WHERE email = %s", email) is True
    anon.post(f"/unsubscribe/{ut}")
    assert sql.scalar("SELECT newsletter_subscribed FROM users WHERE email = %s", email) is False
    assert sql.one("SELECT 1 AS x FROM users WHERE email = %s", email)                  # the account itself stays
    assert anon.post(f"/unsubscribe/{ut}").status_code == 200                            # twice is harmless
    assert anon.get("/unsubscribe/nope").status_code == 400 and anon.post("/unsubscribe/nope").status_code == 400


# --------------------------------------------------------------------------- delivery off the request thread
def test_forgot_password_answers_before_a_slow_provider_delivers(app, configured, monkeypatch, mail):
    email = unique("slow")
    post(fresh(app), "/signup", {"email": email, "password": PW}, ip="4.0.0.1")
    mail.clear()
    monkeypatch.delenv("EMAIL_SEND_SYNC")
    gate = mail.hold()
    for i in range(3):
        assert post(fresh(app), "/forgot-password", {"email": email if i < 2 else unique("x")}, ip=f"4.1.0.{i}").status_code == 200
    assert mail.emails == []                                                             # nothing delivered yet
    gate.set()
    email_service.wait_for_pending(10)
    assert len(mail.emails) == 2                                                         # the two real accounts' links


def test_a_server_without_a_free_thread_loses_the_mail_not_the_sign_up(app, sql, configured, monkeypatch, mail, caplog):
    def no_thread(_self):
        raise RuntimeError("can't start new thread")
    email, reader = unique("busy"), unique("reader")
    with monkeypatch.context() as busy:
        busy.delenv("EMAIL_SEND_SYNC")
        busy.setattr(threading.Thread, "start", no_thread)
        c = fresh(app)
        assert post(c, "/signup", {"email": email, "password": PW, "newsletter": "true"}, ip="4.4.0.1").status_code == 200
        assert post(fresh(app), "/subscribe", {"email": reader}, ip="4.4.0.2").status_code == 302
    assert c.get("/dashboard").status_code == 200 and sql.one("SELECT 1 AS x FROM newsletter_subscribers WHERE email = %s", reader)
    assert mail.emails == mail.contacts == []
    for lost in ("welcome/verification email", "newsletter welcome email", "change of the Resend contacts"):
        assert any(lost in line for line in log_lines(caplog)), lost
    email_service.wait_for_pending(10)                                                   # nobody waits for a thread that never ran


def test_the_contact_list_may_know_less_than_we_do(app, configured, monkeypatch, mail, caplog):
    def unknown(*_args, **_kw):
        raise RuntimeError("Contact not found")
    monkeypatch.setattr(resend.Contacts, "update", staticmethod(unknown))
    monkeypatch.setattr(resend.Contacts, "remove", staticmethod(unknown))
    with app.app_context():
        assert email_service.sync_newsletter_contact("ada@example.com", subscribed=False)
        assert email_service.remove_newsletter_contact("ada@example.com")
    assert mail.contacts == [{"email": "ada@example.com", "unsubscribed": True}]          # an opt-out counts all the same
    lines = [(r.levelname, r.getMessage()) for r in caplog.records if r.name == "syllabix.email"]
    assert lines == [("INFO", "No Resend contact to remove for a deleted account.")]


def test_a_provider_failure_inside_the_background_thread_is_logged_not_raised(app, configured, monkeypatch, mail, caplog):
    email = unique("fail")
    post(fresh(app), "/signup", {"email": email, "password": PW}, ip="4.3.0.0")
    monkeypatch.delenv("EMAIL_SEND_SYNC")
    mail.fail = True
    r = post(fresh(app), "/forgot-password", {"email": email}, ip="4.3.0.1")
    email_service.wait_for_pending(10)
    assert r.status_code == 200 and any("failed" in x.lower() for x in log_lines(caplog))


# --------------------------------------------------------------------------- the verify banner
def render_banner(app, user_id=None):
    with app.test_request_context("/"):
        if user_id is not None:
            session.update(user_id=user_id, sv=0, username="u", csrf_token="T")
        return render_template_string('{% include "partials/verify_banner.html" %}')


def test_the_verify_banner_is_self_contained_and_only_for_unverified_users(app, make_user, sql):
    uid = make_user(email_verified=False)
    b = render_banner(app, uid)
    address = sql.scalar("SELECT email FROM users WHERE id = %s", uid)
    assert 'id="spvb"' in b and 'data-endpoint="/resend-verification"' in b and "Send it again" in b
    assert f"We’ve sent a link to {address}." in b and "when you signed up" not in b
    assert "x-data" not in b and "Dismiss" in b                                          # no Alpine / Tailwind
    assert "sessionStorage" in b and 'method="POST" action="/resend-verification"' in b  # no-JS fallback
    assert "spvb" not in render_banner(app)                                              # signed out
    sql("UPDATE users SET email_verified = TRUE WHERE id = %s", uid)
    assert "spvb" not in render_banner(app, uid)


# --------------------------------------------------------------------------- another address
@pytest.fixture
def moved(make_client, configured, mail, sql):
    """A student with a password and a confirmed address -> their client, with ``to(address)`` and what the mails say."""
    c = make_client(password_hash=generate_password_hash(PW), email=unique("old"), email_verified=True)
    c.old = sql.scalar("SELECT email FROM users WHERE id = %s", c.user_id)
    c.to = lambda address: c.post("/api/settings", json={"changes": {"email": address}, "password": PW})
    c.account = lambda: sql.one("SELECT email, email_verified FROM users WHERE id = %s", c.user_id)
    c.mails = lambda: [(m["to"][0], m["subject"]) for m in mail.emails]
    c.link = lambda: next(re.search(r"https://app\.example\.com(/restore-address/[\w\-\.]+)", m["html"]).group(1) for m in mail.emails if m["to"][0] == c.old)
    return c


def test_a_new_address_is_asked_to_confirm_and_the_old_one_is_told(moved, app):
    new = unique("new")
    r = moved.to(new)
    assert r.get_json()["confirmation_sent"] is True and moved.account() == {"email": new, "email_verified": False}
    assert moved.mails() == [(moved.old, "Your Syllabix email address was changed"), (new, "Confirm your email address")]        # no second “Welcome aboard”
    assert f"We’ve sent a link to {new}." in moved.raw.get("/planner").get_data(as_text=True)
    again = moved.to(moved.old).get_json()
    assert again["confirmation_sent"] is False and len(moved.mails()) == 2                       # one a minute, and an unconfirmed one isn't told


def test_a_mistyped_address_gets_no_way_into_the_account(make_client, configured, mail, sql):
    """It was never confirmed, so it may be a stranger's. The notice would have been their key."""
    c = make_client(password_hash=generate_password_hash(PW), email=unique("typo"), email_verified=False)
    right = unique("right")
    assert c.post("/api/settings", json={"changes": {"email": right}, "password": PW}).status_code == 200
    assert [m["to"][0] for m in mail.emails] == [right]


def test_this_was_not_me(moved, app, sql, mail):
    """The link in the notice: the old address is back, everybody is signed out, and a new password can be chosen at once."""
    moved.to(unique("thief"))
    sql("DELETE FROM auth_throttle")
    moved.to(unique("thief"))                                                                   # and once more, to cover it up
    post(fresh(app), "/forgot-password", {"email": moved.account()["email"]})
    thiefs_link = last_link(mail, "reset-password")
    victim = app.test_client()
    page = victim.get(moved.link())
    assert page.status_code == 200 and "Put your address back?" in page.get_data(as_text=True) and moved.old in page.get_data(as_text=True)
    assert moved.account()["email"] != moved.old and moved.get("/api/settings").status_code == 200        # looking changes nothing
    r = victim.post(moved.link(), data={"csrf_token": token(victim)})
    assert r.status_code == 302 and r.headers["Location"].startswith("/reset-password/")
    assert moved.account() == {"email": moved.old, "email_verified": True} and moved.get("/api/settings").status_code == 401
    assert victim.get(f"/reset-password/{thiefs_link}").status_code == 400
    r = post(victim, r.headers["Location"], {"password": "Br4nd-New-Passw0rd!", "confirm_password": "Br4nd-New-Passw0rd!"})
    assert r.status_code == 200 and post(fresh(app), "/login", {"email": moved.old, "password": "Br4nd-New-Passw0rd!"}).status_code == 200


def test_that_link_ends_after_a_week_and_opens_nothing_else(moved, app, sql, make_user, monkeypatch):
    moved.to(unique("new"))
    victim, link, new = app.test_client(), moved.link(), moved.account()["email"]
    with app.app_context():
        verify = email_service.make_verification_token(moved.old)
    for bad in ("garbage", link.rpartition("/")[2] + "x", verify):
        r = victim.get(f"/restore-address/{bad}")
        assert r.status_code == 400 and "This link isn’t valid" in r.get_data(as_text=True)
    assert victim.get(f"/verify-email/{link.rpartition('/')[2]}").status_code == 400                      # nor the other way round
    make_user(email=moved.old)                                                                  # somebody else has it now
    victim.get("/login")
    assert victim.post(link, data={"csrf_token": token(victim)}).status_code == 400 and moved.account()["email"] == new
    monkeypatch.setattr(email_service, "RESTORE_DAYS", -1)
    r = victim.get(link)
    assert r.status_code == 410 and "This link has expired" in r.get_data(as_text=True)


def test_the_link_never_reaches_a_log(moved, caplog):
    moved.to(unique("new"))
    record = logging.LogRecord("werkzeug", logging.INFO, "", 0, 'GET %s HTTP/1.1', (moved.link(),), None)
    assert password_reset.hide_links(record) and record.getMessage() == "GET /restore-address/... HTTP/1.1"
    assert not any("/restore-address/" in line for line in log_lines(caplog))


@pytest.mark.parametrize("path, needle", [
    ("/about", "Your planner plans for a week that never happens."), ("/forgot-password", "Reset your password"),
    ("/login", "Forgot password?"), ("/reset-password/garbage", "This link isn’t valid"),
    ("/unsubscribe/garbage", "This link isn’t valid"), ("/restore-address/garbage", "This link isn’t valid")])
def test_mail_related_pages_render(anon, path, needle):
    r = anon.get(path)
    assert r.status_code in (200, 400) and needle in r.get_data(as_text=True)


def test_the_about_page_contract(anon, app):
    b = anon.get("/about").get_data(as_text=True)
    assert all(f'href="/#{x}"' in b for x in ("demo", "engine", "how"))
    assert all(x in b for x in ("Zero-Friction Capture", "Context-Aware Pacing", "Deterministic Control"))
    assert 'href="/#demo"' in b and 'href="/signup"' in b
    assert 'x-data="newsletter"' in b and 'action="/subscribe"' in b and 'name="csrf_token"' in b
    assert all(f'href="/{x}"' in b for x in ("login", "signup", "about", "privacy", "terms"))
    assert "resend_verification" in app.view_functions and "verify_email" in app.view_functions


def test_a_mail_that_cannot_be_written_keeps_nobody_from_changing_the_address(moved, monkeypatch, caplog):
    def broken(*_args, **_kw):
        raise RuntimeError("a template with a mistake in it")
    monkeypatch.setattr(email_service, "_render", broken)
    new = unique("new")
    assert moved.to(new).status_code == 200 and moved.account() == {"email": new, "email_verified": False}
    assert moved.mails() == []
    for what in "Could not prepare the notice about a new address.", "Could not prepare verification email.":
        assert what in log_lines(caplog)

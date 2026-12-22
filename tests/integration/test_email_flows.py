"""The mail engine (backend/email_service.py) with Resend stubbed in-process: signed tokens
(purpose-separated, expiring), the graceful fallback when Resend isn't configured (dev links
logged, never in production), the newsletter welcome + RFC 8058 one-click unsubscribe, delivery
off the request thread (proved with a held send, not timing), and the verify banner. Ported from
the never-run backend/mail_engine_smoke.py."""
import logging
import re
import uuid

import pytest
from flask import render_template_string, session

import email_service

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
        r = email_service.make_reset_token(7, "hash-1")
        u = email_service.make_unsubscribe_token("A@B.com")
        assert email_service.read_verification_token(v) == ("ok", "a@b.com")
        assert email_service.read_reset_token(r)[:2] == ("ok", 7)
        assert email_service.read_reset_token(r)[2] == email_service.password_fingerprint("hash-1")
        assert email_service.read_unsubscribe_token(u) == ("ok", "a@b.com")
        assert email_service.read_verification_token(v[:-2] + "xx")[0] == "invalid"
        assert email_service.read_reset_token(r + "x")[0] == "invalid" and email_service.read_unsubscribe_token("junk")[0] == "invalid"
        assert email_service.read_reset_token(v)[0] == "invalid" and email_service.read_verification_token(r)[0] == "invalid"
        assert email_service.read_unsubscribe_token(v)[0] == "invalid"
        assert email_service.password_fingerprint("hash-1") != email_service.password_fingerprint("hash-2")


def test_token_lifetimes(app, monkeypatch):
    assert email_service.RESET_MAX_AGE_SECONDS == 3600 and email_service.VERIFY_MAX_AGE_SECONDS == 48 * 3600
    with app.app_context():
        r = email_service.make_reset_token(7, "hash-1")
        u = email_service.make_unsubscribe_token("a@b.com")
        monkeypatch.setattr(email_service, "RESET_MAX_AGE_SECONDS", -1)                 # instead of sleeping
        assert email_service.read_reset_token(r)[0] == "expired"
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


def test_without_resend_the_reset_link_is_logged_and_works(app, unconfigured, caplog):
    email = unique("dev")
    post(fresh(app), "/signup", {"email": email, "password": PW})
    caplog.clear()
    r = post(fresh(app), "/forgot-password", {"email": email}, ip="1.1.1.9")
    assert r.status_code == 200 and r.get_json()["success"]
    dev = [x for x in log_lines(caplog) if "[password-reset]" in x]
    assert dev and "/reset-password/" in dev[0]
    link = re.search(r"/reset-password/([\w\-\.]+)", dev[0]).group(1)
    page = app.test_client().get(f"/reset-password/{link}")
    assert page.status_code == 200 and "Choose a new password" in page.get_data(as_text=True)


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


def test_the_api_newsletter_endpoint_also_welcomes(app, configured, mail):
    r = post(fresh(app), "/api/newsletter", {"email": unique("api")}, ip="8.8.8.6")
    assert r.status_code == 200 and len(mail.emails) == 1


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
    assert 'id="spvb"' in b and 'data-endpoint="/resend-verification"' in b and "Resend verification email" in b
    assert "x-data" not in b and "Dismiss" in b                                          # no Alpine / Tailwind
    assert "sessionStorage" in b and 'method="POST" action="/resend-verification"' in b  # no-JS fallback
    assert "spvb" not in render_banner(app)                                              # signed out
    sql("UPDATE users SET email_verified = TRUE WHERE id = %s", uid)
    assert "spvb" not in render_banner(app, uid)


@pytest.mark.parametrize("path, needle", [
    ("/about", "Your planner plans for a week that never happens."), ("/forgot-password", "Reset your password"),
    ("/login", "Forgot password?"), ("/reset-password/garbage", "This link isn’t valid"),
    ("/unsubscribe/garbage", "This link isn’t valid")])
def test_mail_related_pages_render(anon, path, needle):
    r = anon.get(path)
    assert r.status_code in (200, 400) and needle in r.get_data(as_text=True)


def test_the_about_page_contract(anon, app):
    b = anon.get("/about").get_data(as_text=True)
    assert all(f'href="/#{x}"' in b for x in ("demo", "engine", "how"))
    assert all(x in b for x in ("Zero-Friction Capture", "Context-Aware Pacing (Syllabix Intelligence)", "Deterministic Control"))
    assert 'href="/#demo"' in b and 'href="/signup"' in b
    assert 'x-data="newsletter"' in b and 'action="/subscribe"' in b and 'name="csrf_token"' in b
    assert all(f'href="/{x}"' in b for x in ("login", "signup", "about", "privacy", "terms"))
    assert "resend_verification" in app.view_functions and "verify_email" in app.view_functions

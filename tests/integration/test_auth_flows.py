"""Accounts over HTTP + PostgreSQL (Resend and Google's token endpoint stubbed in-process):
public pages, signup (validation, preserved input, generated usernames, non-blocking mail),
email verification, login (case-insensitive, legacy accounts, no enumeration), rate limits
(per account, per IP, spoofed X-Forwarded-For), sessions invalidated by a password change,
password reset, Google Sign-In (PKCE/state/nonce/audience, the pre-hijack guard), the
newsletter, and account deletion. Merged from tests/part1_smoke.py and the never-run
backend/auth_email_smoke.py."""
import base64
import json
import re
import time
import urllib.parse
import uuid

import pytest
import requests
from psycopg_pool import PoolTimeout
from werkzeug.security import generate_password_hash

import app as appmod
import db
import email_service
import password_reset
import throttle
from support.fakes import FakeResp

PW = "Str0ng-Passw0rd!"
BASE = "https://sp.example.com"


@pytest.fixture(autouse=True)
def mail_configured(monkeypatch, resend_fake, sql):
    monkeypatch.setenv("RESEND_API_KEY", "re_test")
    monkeypatch.setenv("RESEND_FROM_EMAIL", "Syllabix <hi@example.com>")
    monkeypatch.setenv("RESEND_AUDIENCE_ID", "aud_123")
    monkeypatch.setenv("APP_BASE_URL", BASE)
    monkeypatch.setenv("EMAIL_SEND_SYNC", "1")
    sql("DELETE FROM auth_throttle")
    yield resend_fake
    email_service.wait_for_pending(10)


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


def link_in(payload, kind):
    m = re.search(rf"https://sp\.example\.com/{kind}/[\w\-\.]+", payload["text"])
    return m.group(0) if m else None


def signup(app, email, **extra):
    c = fresh(app)
    r = post(c, "/signup", {"email": email, "password": PW, **extra}, ip=f"10.9.{uuid.uuid4().int % 250}.1")
    assert r.status_code == 200, r.get_data(as_text=True)[:200]
    return c


# --------------------------------------------------------------------------- public pages
@pytest.mark.parametrize("path", ["/", "/about", "/login", "/signup", "/forgot-password", "/terms", "/privacy", "/contact"])
def test_public_pages_render(anon, path):
    assert anon.get(path).status_code == 200


def test_static_assets_and_stale_files(anon):
    assert anon.get("/static/logo.svg").status_code == 200
    assert anon.get("/static/tailwind.config.js").status_code == 404
    assert b'href="/forgot-password"' in anon.get("/login").data
    assert anon.get("/verify-email/garbage").status_code == 400


def test_auth_pages_have_no_alerts_link_out_and_hide_google_when_unconfigured(anon, monkeypatch):
    monkeypatch.delenv("GOOGLE_CLIENT_ID", raising=False)
    auth_js = open(appmod.os.path.join(appmod.os.path.dirname(appmod.__file__), "..", "static", "auth.js")).read()
    for path in ("/login", "/signup"):
        b = anon.get(path).get_data(as_text=True)
        assert "alert(" not in b and "alert(" not in auth_js
        assert all(x in b for x in ('href="/terms"', 'href="/privacy"', 'href="/#demo"', 'href="/"'))
        assert "Continue with Google" not in b
    b = anon.get("/signup").get_data(as_text=True)
    assert 'name="username"' not in b and 'name="confirm_password"' not in b and 'name="terms_accepted"' not in b
    assert 'name="newsletter"' in b and not re.search(r'name="newsletter"[^>]*\bchecked\b', b)
    assert "Forgot password?" in anon.get("/login").get_data(as_text=True)


# --------------------------------------------------------------------------- signup + verification
def test_signup_creates_a_logged_in_unverified_account_with_generated_names(app, sql):
    domain = f"{uuid.uuid4().hex[:6]}.school.edu"
    c = fresh(app)
    r = post(c, "/signup", {"email": f"Alex.Smith@{domain}", "password": PW, "timezone": "America/New_York"})
    j = r.get_json()
    assert r.status_code == 200 and j["success"] and j["redirect"] == "/dashboard"
    u = sql.one("SELECT * FROM users WHERE email = %s", f"alex.smith@{domain}")
    assert u["username"].startswith("alex.smith") and u["display_name"] == "Alex Smith"
    assert u["timezone"] == "America/New_York" and u["email_verified"] is False and u["newsletter_subscribed"] is False
    with c.session_transaction() as s:
        assert all(k in s for k in ("user_id", "username", "sv", "csrf_token")) and s["sv"] == 0
    assert c.get("/dashboard").status_code == 200                                     # not blocked on verification
    c2 = fresh(app)                                                                    # a second alex.smith elsewhere
    post(c2, "/signup", {"email": f"alex.smith@other-{domain}", "password": PW}, ip="3.3.3.3")
    other = sql.scalar("SELECT username FROM users WHERE email = %s", f"alex.smith@other-{domain}")
    assert other.startswith("alex.smith") and other != u["username"]
    r = post(c, "/signup", {"email": unique("x"), "password": PW})
    assert r.status_code in (200, 302)                                                  # signed in: no second account
    assert sql.scalar("SELECT COUNT(*) FROM users WHERE email LIKE %s", f"%@{domain}") == 1


@pytest.mark.parametrize("local, check", [("jo_doe+study", lambda u: "+" not in u), ("!!!", lambda u: u.startswith("user"))])
def test_odd_email_local_parts_get_sane_usernames(app, sql, local, check):
    email = unique(local)
    signup(app, email)
    assert check(sql.scalar("SELECT username FROM users WHERE email = %s", email.lower()))


@pytest.mark.parametrize("data, status, needle", [
    ({"password": "short"}, 400, "12+"), ({"email": "not-an-email", "password": PW}, 400, None),
    ({"email": "  ", "password": PW}, 400, "fill in all fields"), ({"password": ""}, 400, "fill in all fields"),
    ({"password": PW, "confirm_password": PW + "x"}, 400, "do not match"),
    ({"password": PW, "username": "x" * 51}, 400, "50 characters"),
])
def test_signup_validation(app, data, status, needle):
    body = {"email": unique("weak"), **data}
    r = post(fresh(app), "/signup", body)
    assert r.status_code == status and (needle is None or needle in r.get_json()["error"])


def test_an_older_app_may_still_choose_the_username(app, sql):
    name, email, late = f"Ada-{uuid.uuid4().hex[:8]}", unique("ada"), unique("late")
    signup(app, email, username=f" {name} ", confirm_password=PW)
    assert sql.scalar("SELECT username FROM users WHERE email = %s", email) == name
    r = post(fresh(app), "/signup", {"email": late, "password": PW, "username": name})
    assert (r.status_code, r.get_json()["code"]) == (409, "USER_EXISTS") and "username is already taken" in r.get_json()["error"]
    assert sql.one("SELECT 1 AS x FROM users WHERE email = %s", late) is None


def test_signing_up_and_out_without_javascript(app):
    c = fresh(app)
    r = post(c, "/signup", {"email": unique("plain"), "password": PW}, ajax=False, ip="10.8.0.3")
    assert r.status_code == 302 and r.headers["Location"].endswith("/dashboard") and c.get("/dashboard").status_code == 200
    r = post(c, "/logout", ajax=False)
    assert r.status_code == 302 and r.headers["Location"].endswith("/login") and c.get("/dashboard").status_code == 302


def test_duplicate_emails_are_rejected_case_insensitively(app):
    email = unique("dup")
    signup(app, email)
    for variant in (email, email.upper()):
        r = post(fresh(app), "/signup", {"email": variant, "password": PW})
        assert r.status_code == 409 and "already exists" in r.get_json()["error"]


def test_two_sign_ups_with_one_email_at_the_same_moment_make_one_account(app, sql, meet, at_once):
    email = unique("twins")
    meet(appmod, "generate_password_hash")            # both have checked that the email is free before either saves
    one, two = fresh(app), fresh(app)
    first, second = at_once(*[lambda c=c: post(c, "/signup", {"email": email, "password": PW}, ip="10.8.0.1") for c in (one, two)])
    assert sorted((first.status_code, second.status_code)) == [200, 409]
    loser = next(r for r in (first, second) if r.status_code == 409)
    assert loser.get_json()["code"] == "USER_EXISTS" and sql.scalar("SELECT COUNT(*) FROM users WHERE email = %s", email) == 1
    assert sorted(c.get("/dashboard").status_code for c in (one, two)) == [200, 302]       # only the winner is signed in


def test_a_database_failure_during_sign_up_leaves_no_account_and_no_session(app, sql):
    email = unique("refused")
    sql("""CREATE FUNCTION test_reject_user() RETURNS trigger LANGUAGE plpgsql AS
           $$ BEGIN RAISE EXCEPTION 'disk full'; END $$""")
    sql("CREATE TRIGGER test_reject_user BEFORE INSERT ON users FOR EACH ROW EXECUTE FUNCTION test_reject_user()")
    c = fresh(app)
    try:
        r = post(c, "/signup", {"email": email, "password": PW}, ip="10.8.0.2")
    finally:
        sql("DROP FUNCTION test_reject_user() CASCADE")
    assert r.status_code == 500 and r.get_json()["code"] == "SIGNUP_FAILED" and "disk full" not in r.get_data(as_text=True)
    assert sql("SELECT id FROM users WHERE email = %s", email) == [] and c.get("/dashboard").status_code == 302
    assert post(c, "/signup", {"email": email, "password": PW}, ip="10.8.0.2").status_code == 200


def test_a_non_js_signup_error_rerenders_with_the_email_preserved(app):
    email = unique("keep")
    r = post(fresh(app), "/signup", {"email": email, "password": "weak"}, ajax=False)
    b = r.get_data(as_text=True)
    assert r.status_code == 400 and f'value="{email}"' in b and "12+" in b and "auth-error" in b


def test_signup_does_not_wait_for_the_mail_provider(app, monkeypatch, mail_configured):
    """Deterministic replacement for the old 1.2 s sleep: the fake send is held open, so the email
    can only arrive after the request returned."""
    monkeypatch.delenv("EMAIL_SEND_SYNC")
    gate = mail_configured.hold()
    email = unique("ada")
    c = fresh(app)
    r = post(c, "/signup", {"email": email, "password": PW, "timezone": "America/New_York"})
    assert r.status_code == 200 and r.get_json()["success"]
    assert mail_configured.emails == []                                               # still queued behind the gate
    gate.set()
    email_service.wait_for_pending(10)
    assert len(mail_configured.emails) == 1 and mail_configured.emails[0]["to"] == [email.lower()]


def test_the_verification_email_link_verifies_the_account(app, sql, mail_configured):
    email = unique("sam")
    c = signup(app, email, newsletter="true")
    mail = mail_configured.emails[-1]
    assert mail["to"] == [email.lower()] and mail["from"] == "Syllabix <hi@example.com>"
    link = link_in(mail, "verify-email")
    assert link and link in mail["html"] and "/verify-email/" in mail["text"]
    assert sql.scalar("SELECT newsletter_subscribed FROM users WHERE email = %s", email.lower()) is True
    assert sql.one("SELECT 1 AS x FROM newsletter_subscribers WHERE email = %s", email.lower())
    assert mail_configured.contacts and mail_configured.contacts[-1]["unsubscribed"] is False
    path = urllib.parse.urlparse(link).path
    r = c.get(path)
    assert r.status_code == 200 and "Email verified" in r.get_data(as_text=True)
    assert sql.scalar("SELECT email_verified FROM users WHERE email = %s", email.lower()) is True
    assert c.get(path).status_code == 200                                                # idempotent
    anon = app.test_client()
    assert 'href="/login"' in anon.get(path).get_data(as_text=True)                     # works logged out too
    assert anon.get(path[:-5] + ("B" if path[-5] == "A" else "A") + path[-4:]).status_code == 400


def test_expired_and_orphaned_verification_tokens(app, monkeypatch):
    with app.app_context():
        tok = email_service.make_verification_token(unique("late"))
        ghost = email_service.make_verification_token("nobody@nowhere.example")
    assert app.test_client().get(f"/verify-email/{ghost}").status_code == 400          # valid token, no such user
    monkeypatch.setattr(email_service, "VERIFY_MAX_AGE_SECONDS", -1)                   # instead of sleeping past max_age
    r = app.test_client().get(f"/verify-email/{tok}")
    assert r.status_code == 410 and "expired" in r.get_data(as_text=True)


def test_resend_verification_is_limited_to_one_a_minute(app, mail_configured):
    c = signup(app, unique("bo"))
    mail_configured.clear()
    r1, r2 = post(c, "/resend-verification"), post(c, "/resend-verification")
    assert r1.status_code == 200 and r2.status_code == 429 and r2.headers.get("Retry-After")
    assert 0 < r2.get_json()["retry_after"] <= 60 and len(mail_configured.emails) == 1
    assert app.test_client().post("/resend-verification", headers={"X-CSRF-Token": "x"}).status_code in (302, 401, 403)


def test_resend_with_mail_unconfigured_is_an_honest_503(app, monkeypatch, sql):
    c = signup(app, unique("vera"))
    monkeypatch.delenv("RESEND_API_KEY")
    sql("DELETE FROM auth_throttle")
    r = post(c, "/resend-verification")
    assert r.status_code == 503 and r.get_json()["code"] == "EMAIL_UNAVAILABLE"


def test_asking_for_another_verification_link_without_javascript(app, sql, mail_configured, monkeypatch):
    email = unique("plain")
    c = signup(app, email)
    mail_configured.clear()

    def ask():
        r = post(c, "/resend-verification", ajax=False)
        return r.status_code, re.search(r'<h1 class="auth-title">(.+?)</h1>', r.get_data(as_text=True)).group(1), r.headers
    assert ask()[:2] == (200, "Check your inbox") and [m["to"] for m in mail_configured.emails] == [[email]]
    status, title, headers = ask()
    assert (status, title) == (429, "Please wait a bit") and 0 < int(headers["Retry-After"]) <= 60
    sql("DELETE FROM auth_throttle")
    with monkeypatch.context() as unconfigured:
        unconfigured.delenv("RESEND_API_KEY")
        assert ask()[:2] == (200, "We couldn’t send that")
    sql("UPDATE users SET email_verified = TRUE WHERE email = %s", email)
    assert ask()[:2] == (200, "Email verified") and post(c, "/resend-verification").get_json()["verified"] is True
    assert len(mail_configured.emails) == 1                                              # only the very first one was sent


def test_a_verification_link_needs_an_account_with_an_address(app, login, make_user, mail_configured):
    nameless = login(make_user(email=None))
    r = nameless.post("/resend-verification")
    assert (r.status_code, r.get_json()["code"]) == (400, "NO_EMAIL")
    r = nameless.post("/resend-verification", xhr=False)
    assert r.status_code == 400 and "This link isn’t valid" in r.get_data(as_text=True)
    r = post(fresh(app), "/resend-verification", ajax=False)                               # nobody is signed in
    assert r.status_code == 302 and r.headers["Location"].endswith("/login") and mail_configured.emails == []


def test_a_resend_outage_never_breaks_signup(app, mail_configured):
    mail_configured.fail = True
    r = post(fresh(app), "/signup", {"email": unique("fail"), "password": PW, "newsletter": "true"}, ip="2.2.2.2")
    assert r.status_code == 200 and r.get_json()["success"]


# --------------------------------------------------------------------------- login + sessions
@pytest.fixture
def legacy(sql):
    """An account from before email login: mixed-case stored email, login by username too."""
    name = f"legacy{uuid.uuid4().hex[:6]}"
    email = f"Legacy.{name}@Example.com"
    sql.insert("users", username=name, email=email, password_hash=generate_password_hash("Legacy-Pass-123!"),
               email_verified=False)
    return name, email


def test_login_by_email_is_case_insensitive_and_legacy_accounts_still_work(app, legacy):
    email = unique("lo")
    signup(app, email)
    assert post(fresh(app), "/login", {"email": email, "password": PW}).status_code == 200
    assert post(fresh(app), "/login", {"email": email.upper(), "password": PW}).status_code == 200
    name, legacy_email = legacy
    assert post(fresh(app), "/login", {"email": legacy_email.lower(), "password": "Legacy-Pass-123!"}).status_code == 200
    assert post(fresh(app), "/login", {"email": name, "password": "Legacy-Pass-123!"}).status_code == 200
    c = fresh(app)
    assert post(c, "/login", {"username": name, "password": "Legacy-Pass-123!"}).status_code == 200
    with c.session_transaction() as s:
        assert s["username"] == name and all(k in s for k in ("user_id", "username", "sv", "csrf_token"))


def test_failed_logins_never_reveal_which_part_was_wrong(app):
    email = unique("enum")
    signup(app, email)
    wrong = post(fresh(app), "/login", {"email": email, "password": "wrong"})
    ghost = post(fresh(app), "/login", {"email": unique("ghost"), "password": "whatever"})
    assert wrong.status_code == ghost.status_code == 401
    assert wrong.get_json()["error"] == ghost.get_json()["error"] == "Invalid email or password."
    page = post(fresh(app), "/login", {"email": email, "password": "wrong"}, ajax=False)
    b = page.get_data(as_text=True)
    assert page.status_code == 401 and f'value="{email}"' in b and "Invalid email or password." in b
    assert "wrong" not in b.split('name="password"')[1].split(">")[0]                    # never echoed back


def test_login_without_a_csrf_token_is_refused_with_an_inline_message(app):
    c = app.test_client()
    r = c.post("/login", data={"email": "a@b.co", "password": "x"}, headers={"X-Forwarded-For": "7.7.7.7"})
    assert r.status_code == 302
    page = c.get("/login").get_data(as_text=True)
    assert "Your form expired" in page and "auth-error" in page


def test_logging_out_in_a_tab_that_is_signed_out_already_just_leads_to_the_login(client):
    old = client.csrf
    assert client.raw.post("/logout", data={"csrf_token": old}).headers["Location"] == "/login"
    client.raw.get("/login")                                                                     # the other tab, with a new session
    r = client.raw.post("/logout", data={"csrf_token": old}, headers={"Referer": "http://localhost/dashboard"})
    assert r.headers["Location"] == "/login" and "expired" not in client.raw.get("/login").get_data(as_text=True)


def test_logout_ends_the_session(app):
    c = signup(app, unique("bye"))
    assert c.get("/dashboard").status_code == 200
    assert post(c, "/logout").status_code in (200, 302)
    assert c.get("/dashboard").status_code == 302


def test_changing_the_password_signs_out_every_other_browser(app, sql):
    email = unique("mia")
    first = signup(app, email)
    second = fresh(app)
    assert post(second, "/login", {"email": email, "password": PW}).status_code == 200
    new = "N3w-Passw0rd-Here!"
    r = first.post("/api/settings/password", json={"current_password": PW, "new_password": new, "confirm_password": new},
                   headers={"X-CSRF-Token": token(first)})
    assert r.status_code == 200, r.get_data(as_text=True)[:200]
    assert second.get("/dashboard").status_code == 302                                   # stale session version
    assert first.get("/dashboard").status_code == 200                                    # the browser that changed it
    assert post(fresh(app), "/login", {"email": email, "password": new}).status_code == 200


# --------------------------------------------------------------------------- rate limits
def test_failed_logins_lock_one_account_without_affecting_others(app):
    victim, other = unique("victim"), unique("other")
    signup(app, other)
    c = fresh(app)
    codes = [post(c, "/login", {"email": victim, "password": "bad"}, ip=f"10.0.0.{i}").status_code for i in range(8)]
    assert codes == [401] * 8
    r = post(c, "/login", {"email": victim, "password": "bad"}, ip="10.0.0.99")
    assert r.status_code == 429 and int(r.headers["Retry-After"]) > 0 and "Too many attempts" in r.get_json()["error"]
    assert post(c, "/login", {"email": other, "password": PW}, ip="10.0.0.98").status_code == 200


def test_the_per_ip_cap_cannot_be_dodged_with_a_spoofed_forwarded_for(app, sql):
    c = fresh(app)
    for i in range(25):
        post(c, "/login", {"email": unique(f"u{i}"), "password": "bad"}, ip="8.8.8.8")
    assert post(c, "/login", {"email": unique("fresh"), "password": "bad"}, ip="8.8.8.8").status_code == 429
    assert post(c, "/login", {"email": unique("fresh"), "password": "bad"}, ip="8.8.4.4").status_code == 401
    sql("DELETE FROM auth_throttle")
    for i in range(25):
        c.post("/login", data={"email": unique(f"s{i}"), "password": "bad"},
               headers={"X-CSRF-Token": token(c), "X-Requested-With": "XMLHttpRequest", "X-Forwarded-For": f"1.2.3.{i}, 5.5.5.5"})
    r = c.post("/login", data={"email": unique("z"), "password": "bad"},
               headers={"X-CSRF-Token": token(c), "X-Requested-With": "XMLHttpRequest", "X-Forwarded-For": "99.99.99.99, 5.5.5.5"})
    assert r.status_code == 429
    rows = sql("SELECT key FROM auth_throttle LIMIT 5")
    assert rows and all(re.fullmatch(r"[0-9a-f]{64}", r["key"]) for r in rows)        # hashed, no raw emails or IPs


def test_successful_logins_are_never_throttled(app):
    email = unique("ok")
    signup(app, email)
    assert [post(fresh(app), "/login", {"email": email, "password": PW}, ip="6.6.6.6").status_code for _ in range(10)] == [200] * 10


def test_guesses_sent_together_do_not_all_pass_the_last_free_slot(app, sql, meet, at_once):
    """Counting after the password check let every request through that started before the first one was counted."""
    email = unique("together")
    a, b = fresh(app), fresh(app)
    assert [post(a, "/login", {"email": email, "password": "bad"}, ip=f"10.1.0.{i}").status_code for i in range(7)] == [401] * 7
    meet(throttle, "_wait", patience=0.5)                           # with the lock, the second one can't look yet
    codes = at_once(*(lambda c=c: post(c, "/login", {"email": email, "password": "bad"}, ip="10.1.1.1").status_code for c in (a, b)))
    assert sorted(codes) == [401, 429]


def test_signups_are_capped_per_ip_per_hour(app):
    c = fresh(app)
    codes = [post(c, "/signup", {"email": unique(f"bulk{i}"), "password": "weak"}, ip="11.11.11.11").status_code for i in range(16)]
    assert codes[-1] == 429


# --------------------------------------------------------------------------- password reset
def test_forgot_and_reset_password_end_to_end(app, sql, mail_configured):
    email = unique("ada")
    c = signup(app, email)
    old_hash = sql.scalar("SELECT password_hash FROM users WHERE email = %s", email)
    old_sv = sql.scalar("SELECT session_version FROM users WHERE email = %s", email)
    mail_configured.clear()
    a = fresh(app)
    r = post(a, "/forgot-password", {"email": email.upper()})
    msg = r.get_json()["message"]
    assert r.status_code == 200 and "If an account exists" in msg
    ghost = post(a, "/forgot-password", {"email": unique("nobody")}, ip="9.9.9.8")
    assert ghost.get_json() == r.get_json()                                             # no enumeration
    assert len(mail_configured.emails) == 1 and "Reset your Syllabix password" in mail_configured.emails[0]["subject"]
    m = mail_configured.emails[0]
    assert 'name="color-scheme"' in m["html"] and 'bgcolor="#FAFAFA"' in m["html"] and "display:none;max-height:0" in m["html"]
    link = link_in(m, "reset-password")
    path = urllib.parse.urlparse(link).path
    assert f"/reset-password/{path.rsplit('/', 1)[1]}" in m["text"]
    page = app.test_client().get(path)
    assert page.status_code == 200 and "Choose a new password" in page.get_data(as_text=True)
    rc = fresh(app)
    assert post(rc, path, {"password": "short"}).status_code == 400
    assert sql.scalar("SELECT password_hash FROM users WHERE email = %s", email) == old_hash
    new = "Br4nd-New-Passw0rd#"
    assert post(rc, path, {"password": new}).status_code == 200
    row = sql.one("SELECT password_hash, email_verified, session_version FROM users WHERE email = %s", email)
    assert row["password_hash"] != old_hash and row["email_verified"] is True and row["session_version"] == old_sv + 1
    assert c.get("/dashboard").status_code in (302, 401)                                 # older session signed out
    assert post(fresh(app), "/login", {"email": email, "password": new}).status_code == 200
    assert post(fresh(app), "/login", {"email": email, "password": PW}).status_code == 401
    assert app.test_client().get(path).status_code == 400                               # single use
    again = post(rc, path, {"password": new + "x"})
    assert again.status_code == 400 and again.get_json()["code"] == "TOKEN_INVALID"


def test_reset_tokens_expire_and_garbage_is_rejected(app, sql, monkeypatch):
    email = unique("exp")
    signup(app, email)
    monkeypatch.setattr(password_reset, "LIFETIME", -password_reset.LIFETIME)
    with db.get_pool().connection() as conn:
        tok = password_reset.issue(conn, email)
    r = app.test_client().get(f"/reset-password/{tok}")
    assert r.status_code == 410 and "expired" in r.get_data(as_text=True)
    assert app.test_client().get("/reset-password/garbage").status_code == 400
    assert app.test_client().get("/reset-password/" + "x" * 30).status_code == 400


@pytest.mark.parametrize("deployment, link", [
    ({"APP_BASE_URL": BASE + "/"}, BASE), ({"APP_BASE_URL": "", "RENDER_EXTERNAL_URL": "https://planner.onrender.com"}, "https://planner.onrender.com"),
    ({"APP_BASE_URL": "", "FLASK_ENV": "production"}, None),
], ids=["configured", "on Render", "nothing configured"])
def test_links_in_mails_never_point_to_the_host_the_request_names(app, monkeypatch, mail_configured, caplog, deployment, link):
    """Otherwise anyone could have a reset mail sent to you whose link leads to their site."""
    email = unique("target")
    signup(app, email)
    mail_configured.clear()
    for name, value in deployment.items():
        monkeypatch.setenv(name, value)
    c, evil = app.test_client(), "http://evil.example"
    c.get("/signup", base_url=evil)
    with c.session_transaction(base_url=evil) as s:
        headers = {"X-CSRF-Token": s["csrf_token"], "X-Forwarded-Host": "evil.example"}
    r = c.post("/forgot-password", base_url=evil, data={"email": email}, headers=headers)
    assert r.status_code == 200
    if link:
        assert f"{link}/reset-password/" in mail_configured.emails[0]["text"] and "evil" not in str(mail_configured.emails)
    else:
        assert mail_configured.emails == [] and "Set APP_BASE_URL" in caplog.text


def test_a_new_address_has_to_be_proven_again(app, sql, mail_configured):
    """A verified mark that survived the change would vouch for an address the student can't read."""
    c = signup(app, unique("first"))
    uid = sql.scalar("SELECT max(id) FROM users")
    sql("UPDATE users SET email_verified = TRUE WHERE id = %s", uid)
    with db.get_pool().connection() as conn:
        old_link = password_reset.issue(conn, sql.scalar("SELECT email FROM users WHERE id = %s", uid))
    assert app.test_client().get(f"/reset-password/{old_link}").status_code == 200

    def change(email):
        mail_configured.clear()
        r = c.post("/api/settings", json={"changes": {"email": email}, "password": PW}, headers={"X-CSRF-Token": token(c)})
        assert r.status_code == 200 and r.get_json()["settings"]["email"] == email
        return sql.scalar("SELECT email_verified FROM users WHERE id = %s", uid)
    sql("DELETE FROM auth_throttle")
    second = unique("second")
    assert change(second) is False
    assert [m["to"][0].split("@")[0] for m in mail_configured.emails] == ["first", "second"]                 # the old one is told
    # A reset link proves its address, so one that went to the old address must not vouch for the new one.
    assert app.test_client().get(f"/reset-password/{old_link}").status_code == 400
    link = link_in(mail_configured.emails[1], "verify-email")
    assert app.test_client().get(urllib.parse.urlparse(link).path).status_code == 200
    assert sql.scalar("SELECT email_verified FROM users WHERE id = %s", uid) is True
    assert change(second) is True and mail_configured.emails == []                         # saved again unchanged
    assert change(unique("third")) is False and [m["to"] for m in mail_configured.emails] == [[second]]     # one link a minute, as elsewhere


def test_reset_requests_are_rate_limited_per_email_and_per_ip(app, sql):
    email = unique("mia")
    signup(app, email)
    a = fresh(app)
    sql("DELETE FROM auth_throttle")
    assert [post(a, "/forgot-password", {"email": email}, ip=f"5.5.5.{i}").status_code for i in range(4)] == [200, 200, 200, 429]
    sql("DELETE FROM auth_throttle")
    codes = [post(a, "/forgot-password", {"email": unique(f"u{i}")}, ip="6.6.6.6").status_code for i in range(11)]
    assert codes[:10] == [200] * 10 and codes[10] == 429
    assert post(a, "/forgot-password", {"email": "not-an-email"}, ip="7.7.7.7").status_code == 400
    page = a.post("/forgot-password", data={"email": email}, headers={"X-CSRF-Token": token(a), "X-Forwarded-For": "7.7.7.9"})
    assert page.status_code == 200 and "If an account exists" in page.get_data(as_text=True)


# --------------------------------------------------------------------------- Google Sign-In
@pytest.fixture
def google(app, monkeypatch, sql):
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "cid.apps.googleusercontent.com")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "gsecret")
    idp = {}

    class Resp:
        status_code = 200

        def __init__(self, body):
            self._b = body

        def json(self):
            return self._b

    def jwt(claims):
        def seg(d):
            return base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()
        return f"{seg({'alg': 'RS256'})}.{seg(claims)}.sig"

    def token_endpoint(url, data=None, timeout=None, **kw):
        assert "oauth2.googleapis.com/token" in url and data.get("code_verifier"), "PKCE verifier missing"
        claims = dict(iss="https://accounts.google.com", aud="cid.apps.googleusercontent.com", exp=int(time.time()) + 600,
                      nonce=idp["nonce"], **idp["claims"])
        claims.update(idp.get("override", {}))
        return Resp({"id_token": jwt(claims)})
    monkeypatch.setattr(appmod.requests, "post", token_endpoint)

    def login(email, sub, name="Grace Hopper", verified=True, override=None, tz="Europe/London", state_ok=True):
        cc = app.test_client()
        r = cc.get(f"/auth/google?tz={tz}")
        qs = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(r.headers["Location"]).query))
        idp.clear()
        idp.update(nonce=qs["nonce"], claims={"sub": sub, "email": email, "email_verified": verified, "name": name},
                   override=override or {})
        r2 = cc.get("/auth/google/callback", query_string={"code": "abc", "state": qs["state"] if state_ok else "WRONG"})
        return cc, r, qs, r2
    return login


def test_google_sign_in_creates_a_verified_passwordless_account(app, google, sql):
    page = app.test_client().get("/login").get_data(as_text=True)
    assert "/auth/google" in page and "Continue with Google" in page
    assert "/auth/google" in app.test_client().get("/signup").get_data(as_text=True)
    email = unique("grace")
    cc, r, qs, r2 = google(email, f"sub-{uuid.uuid4().hex}")
    assert r.status_code == 302 and "accounts.google.com" in r.headers["Location"]
    assert qs.get("code_challenge_method") == "S256" and qs.get("state") and qs.get("nonce")
    assert qs.get("scope") == "openid email profile" and qs["redirect_uri"] == f"{BASE}/auth/google/callback"
    assert r2.status_code == 302 and r2.headers["Location"].endswith("/dashboard")
    row = sql.one("SELECT email_verified, password_set, google_sub, timezone FROM users WHERE email = %s", email)
    assert row["email_verified"] and not row["password_set"] and row["timezone"] == "Europe/London"
    assert cc.get("/dashboard").status_code == 200
    _, _, _, again = google(email, row["google_sub"])
    assert again.headers["Location"].endswith("/dashboard")
    assert sql.scalar("SELECT COUNT(*) FROM users WHERE email = %s", email) == 1


def test_the_pre_hijack_guard_never_merges_an_unverified_password_account(app, google, sql):
    email = unique("victim")
    signup(app, email)
    cv, _, _, r2 = google(email, "sub-attacker-target")
    assert r2.headers["Location"].endswith("/login")
    assert sql.scalar("SELECT google_sub FROM users WHERE email = %s", email) is None and cv.get("/dashboard").status_code == 302
    msg = cv.get("/login").get_data(as_text=True)
    assert "hasn&#39;t been verified yet" in msg or "hasn't been verified yet" in msg
    sql("UPDATE users SET email_verified = TRUE WHERE email = %s", email)
    _, _, _, r2 = google(email, "sub-victim")
    assert r2.headers["Location"].endswith("/dashboard") and sql.scalar("SELECT google_sub FROM users WHERE email = %s", email) == "sub-victim"
    _, _, _, r2 = google(email, "sub-someone-else")
    assert r2.headers["Location"].endswith("/login")                                    # can't take over a linked email


def test_putting_a_strangers_address_on_my_account_does_not_get_me_their_google_sign_in(app, google, sql):
    """The attack: verify my own address, change it to yours, wait until you sign in with Google. You would then
    work in my account, and I would keep the password."""
    attacker = signup(app, unique("attacker"))
    mine = sql.scalar("SELECT max(id) FROM users")
    sql("UPDATE users SET email_verified = TRUE WHERE id = %s", mine)
    victim = unique("stranger")
    r = attacker.post("/api/settings", json={"changes": {"email": victim}, "password": PW}, headers={"X-CSRF-Token": token(attacker)})
    assert r.status_code == 200
    _, _, _, r2 = google(victim, "sub-stranger")
    assert r2.headers["Location"].endswith("/login")
    assert sql.scalar("SELECT google_sub FROM users WHERE id = %s", mine) is None


def test_a_google_account_that_another_tab_created_meanwhile_is_signed_into_not_duplicated(app, google, sql, monkeypatch):
    email, sub, real = unique("hopper"), f"sub-{uuid.uuid4().hex}", appmod.generate_password_hash

    def other_tab_wins(value):                        # runs between "no such account yet" and our own INSERT
        monkeypatch.setattr(appmod, "generate_password_hash", real)
        sql.insert("users", username=f"tab{uuid.uuid4().hex[:8]}", email=email, password_hash="x", email_verified=True, google_sub=sub)
        return real(value)
    monkeypatch.setattr(appmod, "generate_password_hash", other_tab_wins)
    cc, _, _, r2 = google(email, sub)
    assert r2.headers["Location"].endswith("/dashboard") and cc.get("/dashboard").status_code == 200
    assert sql.scalar("SELECT COUNT(*) FROM users WHERE email = %s", email) == 1


@pytest.mark.parametrize("kw", [{"state_ok": False}, {"verified": False}, {"override": {"nonce": "forged"}},
                                {"override": {"aud": "someone-elses-client"}}, {"override": {"iss": "https://evil.example"}},
                                {"override": {"exp": 1}}], ids=["state", "unverified", "nonce", "audience", "issuer", "expired"])
def test_tampered_google_responses_are_rejected(google, sql, kw):
    email = unique("x")
    _, _, _, r2 = google(email, f"sub-{uuid.uuid4().hex}", **kw)
    assert r2.headers["Location"].endswith("/login") and sql.one("SELECT 1 AS x FROM users WHERE email = %s", email) is None


def test_a_timezone_nobody_could_have_picked_is_utc(app, google, sql):
    email = unique("tz")
    _, _, _, r2 = google(email, f"sub-{uuid.uuid4().hex}", tz="x" * 5000)                   # longer than a file name can be
    assert r2.headers["Location"].endswith("/dashboard") and sql.scalar("SELECT timezone FROM users WHERE email = %s", email) == "UTC"
    signup(app, "2" + email, timezone="Europe/" + "x" * 5000)
    assert sql.scalar("SELECT timezone FROM users WHERE email = %s", "2" + email) == "UTC"


def test_a_callback_without_a_flow_is_rejected(app, google):
    assert app.test_client().get("/auth/google/callback?code=a&state=b").headers["Location"].endswith("/login")


@pytest.fixture
def return_from_google(app, google):
    """``return_from_google(**query)``: a browser that started to sign in and now comes back with this address.
    Returns the browser and what the login page tells the student."""
    def back(c=None, **query):
        c = c or app.test_client()
        started = c.get("/auth/google").headers["Location"]
        state = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(started).query))["state"]
        r = c.get("/auth/google/callback", query_string=query or {"code": "abc", "state": state})
        assert r.status_code == 302 and r.headers["Location"].endswith("/login"), r.status_code
        return c, c.get("/login").get_data(as_text=True)
    return back


def id_token(payload):
    """An ID token with this text as its middle part."""
    return "e30." + base64.urlsafe_b64encode(payload.encode()).rstrip(b"=").decode() + ".sig"


@pytest.mark.parametrize("answer", [
    FakeResp(400, {"error": "invalid_grant"}), FakeResp(503, text="busy"), requests.ConnectionError(), requests.Timeout(),
    FakeResp(200, text="<html>Sign in to the school network</html>"), FakeResp(200, {}), FakeResp(200, []),
    FakeResp(200, {"id_token": None}), FakeResp(200, {"id_token": "not-a-token"}), FakeResp(200, {"id_token": "a.%%%.c"}),
    FakeResp(200, {"id_token": id_token("[1, 2]")}), FakeResp(200, {"id_token": id_token('{"aud": "cid.apps.googleusercontent.com", "iss": "accounts.google.com", "exp": "soon"}')}),
], ids=["refused", "busy", "offline", "timeout", "captive-portal", "empty", "list", "null", "no-dots", "not-base64", "claims-are-a-list", "odd-expiry"])
def test_a_sign_in_that_google_does_not_complete_ends_on_the_login_page(return_from_google, monkeypatch, answer):
    def token_endpoint(*_args, **_kw):
        if isinstance(answer, Exception):
            raise answer
        return answer
    monkeypatch.setattr(appmod.requests, "post", token_endpoint)
    c, page = return_from_google()
    assert "We couldn&#39;t complete Google sign-in. Please try again." in page and c.get("/dashboard").status_code == 302


def test_the_login_page_says_why_google_sign_in_did_not_happen(app, return_from_google, monkeypatch):
    assert "Google sign-in was cancelled" in return_from_google(error="access_denied")[1]
    monkeypatch.setattr(appmod, "GOOGLE_SIGNIN_ATTEMPTS", (1, 900))
    return_from_google()                                                                # the one attempt that is allowed
    assert "Too many attempts. Please try again in 15 minutes." in return_from_google()[1]
    c = app.test_client()
    state = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(c.get("/auth/google").headers["Location"]).query))["state"]
    monkeypatch.delenv("GOOGLE_CLIENT_SECRET")                                          # switched off while the student was at Google
    for path in (f"/auth/google/callback?code=abc&state={state}", "/auth/google"):
        assert c.get(path).headers["Location"].endswith("/login")
        assert "Google sign-in isn&#39;t available right now." in c.get("/login").get_data(as_text=True), path


def test_somebody_who_is_signed_in_does_not_sign_in_again(app, google):
    c = signup(app, unique("in"))
    assert c.get("/auth/google").headers["Location"].endswith("/dashboard")


def test_a_google_account_without_a_free_username_is_not_half_created(app, google, sql, monkeypatch, make_user):
    taken = f"taken{uuid.uuid4().hex[:8]}"
    make_user(username=taken)
    monkeypatch.setattr(appmod, "_username_candidate", lambda email, suffix="": taken)
    email = unique("unlucky")
    cc, _, _, r = google(email, f"sub-{uuid.uuid4().hex}")
    assert r.headers["Location"].endswith("/login") and "We couldn&#39;t create your account." in cc.get("/login").get_data(as_text=True)
    assert sql.one("SELECT 1 AS x FROM users WHERE email = %s", email) is None and cc.get("/dashboard").status_code == 302


# --------------------------------------------------------------------------- newsletter
def test_the_newsletter_endpoints(app, sql, mail_configured):
    c = fresh(app)
    email = unique("News").replace("news", "News")
    r = post(c, "/api/newsletter", {"email": email})
    assert r.status_code == 200 and r.get_json()["success"]
    assert sql.one("SELECT 1 AS x FROM newsletter_subscribers WHERE email = %s", email.lower())
    assert any(x["email"] == email.lower() for x in mail_configured.contacts)
    assert c.post("/api/newsletter", json={"email": unique("j")}, headers={"X-CSRF-Token": token(c)}).status_code == 200
    assert post(c, "/api/newsletter", {"email": "nope"}).status_code == 400
    dup = unique("dup")
    assert post(c, "/api/newsletter", {"email": dup}).status_code == post(c, "/api/newsletter", {"email": dup}).status_code == 200
    assert c.post("/api/newsletter", data={"email": unique("y")}, headers={"X-Forwarded-For": "1.1.1.3"}).status_code in (302, 403)
    sql("DELETE FROM auth_throttle")
    for i in range(10):
        post(c, "/api/newsletter", {"email": unique(f"n{i}")}, ip="12.12.12.12")
    r = post(c, "/api/newsletter", {"email": unique("over")}, ip="12.12.12.12")
    assert r.status_code == 429 and r.headers.get("Retry-After")


def test_the_landing_page_subscribe_form_keeps_its_contract(app, sql, mail_configured):
    c = fresh(app)
    email = unique("land")
    r = c.post("/subscribe", data={"email": email, "csrf_token": token(c)}, headers={"X-Forwarded-For": "1.1.1.4"})
    assert r.status_code == 302 and r.headers["Location"].endswith("/#updates")
    assert "Thanks for subscribing" in c.get("/").get_data(as_text=True)
    assert sql.one("SELECT 1 AS x FROM newsletter_subscribers WHERE email = %s", email)
    assert any(x["email"] == email for x in mail_configured.contacts)
    for i in range(10):
        c.post("/subscribe", data={"email": unique(f"l{i}"), "csrf_token": token(c)}, headers={"X-Forwarded-For": "13.13.13.13"})
        c.get("/")
    c.post("/subscribe", data={"email": unique("over"), "csrf_token": token(c)}, headers={"X-Forwarded-For": "13.13.13.13"})
    assert "Too many attempts" in c.get("/").get_data(as_text=True)


@pytest.mark.parametrize("trouble", ["disk full", "no connection"])
def test_a_subscription_that_cannot_be_stored_is_not_confirmed(app, sql, refuses_writes, monkeypatch, mail_configured, trouble):
    def no_connection():
        raise PoolTimeout("couldn't get a connection after 30.00 sec")
    c, email = fresh(app), unique("lost")
    if trouble == "disk full":
        refuses_writes("newsletter_subscribers")
    else:
        monkeypatch.setattr(db, "get_db", no_connection)
    r = post(c, "/api/newsletter", {"email": email})
    assert (r.status_code, r.get_json()["code"]) == (500, "NEWSLETTER_FAILED")
    assert post(c, "/subscribe", {"email": email}, ajax=False).headers["Location"].endswith("/#updates")
    page = c.get("/").get_data(as_text=True)
    assert "We couldn&#39;t save your subscription. Please try again." in page and "Thanks for subscribing" not in page
    assert mail_configured.contacts == mail_configured.emails == []
    assert sql.one("SELECT 1 AS x FROM newsletter_subscribers WHERE email = %s", email) is None


def test_a_newsletter_that_cannot_be_stored_does_not_stop_the_sign_up(app, sql, refuses_writes, mail_configured):
    refuses_writes("newsletter_subscribers")
    email = unique("both")
    c = signup(app, email, newsletter="true")
    assert c.get("/dashboard").status_code == 200
    assert sql.scalar("SELECT newsletter_subscribed FROM users WHERE email = %s", email) is True and mail_configured.contacts == []
    email_service.wait_for_pending(10)
    assert [m["to"] for m in mail_configured.emails] == [[email]]                           # with the link that confirms the address


def test_the_landing_page_refuses_something_that_is_no_address(app, mail_configured):
    c = fresh(app)
    post(c, "/subscribe", {"email": "nope"}, ajax=False)
    assert "Please enter a valid email address." in c.get("/").get_data(as_text=True) and mail_configured.contacts == []


def test_an_unsubscribe_that_fails_says_so_and_changes_nothing(app, sql, refuses_writes, mail_configured):
    email = unique("stay")
    signup(app, email, newsletter="true")
    mail_configured.clear()
    with app.app_context():
        url = f"/unsubscribe/{email_service.make_unsubscribe_token(email)}"

    def subscribed():
        return (sql.scalar("SELECT newsletter_subscribed FROM users WHERE email = %s", email),
                sql.scalar("SELECT COUNT(*) FROM newsletter_subscribers WHERE email = %s", email), mail_configured.updates)
    disk_has_space = refuses_writes("newsletter_subscribers")
    r = app.test_client().post(url)
    assert r.status_code == 500 and "We couldn’t do that" in r.get_data(as_text=True) and subscribed() == (True, 1, [])
    disk_has_space()
    r = app.test_client().post(url)
    assert r.status_code == 200 and "You’re unsubscribed" in r.get_data(as_text=True)
    assert subscribed() == (False, 0, [{"email": email, "unsubscribed": True, "audience_id": "aud_123"}])


# --------------------------------------------------------------------------- account deletion
def test_deleting_a_google_only_account_needs_just_the_confirmation(app, google, sql, mail_configured):
    email = unique("gdel")
    cdel, _, _, _ = google(email, f"sub-{uuid.uuid4().hex}")
    r = cdel.post("/api/settings/delete-account", json={"confirmation": "DELETE"}, headers={"X-CSRF-Token": token(cdel)})
    assert r.status_code == 200 and sql.one("SELECT 1 AS x FROM users WHERE email = %s", email) is None
    email_service.wait_for_pending(10)
    assert mail_configured.removed == [{"email": email, "audience_id": "aud_123"}]


def test_deleting_a_password_account_needs_the_password(app, sql, mail_configured):
    email = unique("pw")
    cp = signup(app, email)
    r = cp.post("/api/settings/delete-account", json={"confirmation": "DELETE", "password": "wrong"},
                headers={"X-CSRF-Token": token(cp)})
    assert r.status_code == 403 and sql.one("SELECT 1 AS x FROM users WHERE email = %s", email) and not mail_configured.removed
    r = cp.post("/api/settings/delete-account", json={"confirmation": "DELETE", "password": PW}, headers={"X-CSRF-Token": token(cp)})
    email_service.wait_for_pending(10)
    assert r.status_code == 200 and mail_configured.removed and mail_configured.removed[0]["email"] == email


def test_a_mail_outage_during_deletion_is_swallowed(app, sql, mail_configured):
    email = unique("boom")
    cq = signup(app, email)
    mail_configured.fail = True
    r = cq.post("/api/settings/delete-account", json={"confirmation": "DELETE", "password": PW}, headers={"X-CSRF-Token": token(cq)})
    email_service.wait_for_pending(10)
    assert r.status_code == 200 and sql.one("SELECT 1 AS x FROM users WHERE email = %s", email) is None


# --------------------------------------------------------------------------- the throttle itself
def test_the_throttle_reports_when_the_blocking_hit_expires_per_bucket_and_normalised_key(app):
    bucket = f"t-{uuid.uuid4().hex[:8]}"
    with app.test_request_context():
        for _ in range(3):
            throttle.record(bucket, "Student@Example.com")
        assert 595 <= throttle.check(bucket, "  student@example.COM ", 3, 600) <= 601         # same key after normalising
        assert throttle.check(bucket, "student@example.com", 4, 600) == 0
        assert throttle.check(bucket + "-other", "student@example.com", 1, 600) == 0
        assert throttle.check(bucket, "someone-else@example.com", 1, 600) == 0


def test_the_throttle_fails_open_rather_than_locking_everyone_out(app, monkeypatch, caplog):
    def down():
        raise RuntimeError("database down")
    with app.test_request_context():
        monkeypatch.setattr(throttle.db, "get_db", down)
        assert throttle.check("login", "a@b.co", 1, 60) == 0
        throttle.record("login", "a@b.co")                                                     # never raises
    assert "Throttle check failed; allowing request." in caplog.text and "Throttle record failed." in caplog.text


def test_a_slot_is_taken_from_every_limit_or_from_none(app, sql):
    def used():
        return sql.scalar("SELECT COUNT(*) FROM auth_throttle")
    minute, hour = ("minute", "k", 1, 60), ("hour", "k", 3, 3600)
    with app.test_request_context():
        assert throttle.acquire(minute, hour) == 0 and used() == 2
        assert 55 <= throttle.acquire(minute, hour) <= 61 and used() == 2                     # refused: nothing counted
        throttle.release("minute", " K ")
        assert used() == 1 and throttle.acquire(minute, hour) == 0
        sql("UPDATE auth_throttle SET created_at = created_at - interval '2 minutes'")
        assert throttle.acquire(minute, hour) == 0
        assert 3400 <= throttle.acquire(minute, hour) <= 3601                                 # the longer of the two waits


def test_acquire_and_release_fail_open_too(app, monkeypatch, caplog):
    with app.test_request_context():
        monkeypatch.setattr(throttle.db, "lock", lambda *a: 1 / 0)
        assert throttle.acquire(("login", "a@b.co", 1, 60)) == 0
        monkeypatch.setattr(throttle, "_digest", lambda key: 1 / 0)
        throttle.release("login", "a@b.co")
    assert "Throttle acquire failed; allowing request." in caplog.text and "Throttle release failed." in caplog.text


def test_recording_a_hit_sometimes_purges_day_old_rows(app, sql, monkeypatch):
    sql("INSERT INTO auth_throttle (bucket, key, created_at) VALUES ('old', 'k', now() - interval '2 days')")
    monkeypatch.setattr(throttle.random, "random", lambda: 0.0)
    with app.test_request_context():
        throttle.record("fresh", "k")
    assert sql.scalar("SELECT COUNT(*) FROM auth_throttle WHERE bucket = 'old'") == 0
    assert sql.scalar("SELECT COUNT(*) FROM auth_throttle WHERE bucket = 'fresh'") == 1

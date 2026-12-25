""""Forgot password?" from the request to the new password: the same answer for everybody, tokens that are stored only as
a hash and work once, races for one token, what withdraws a link, limits, and mail by SMTP (to a server on this computer).
Host headers and Resend: test_auth_flows.py and test_email_flows.py."""
import hashlib
import logging
import re
import threading
import uuid

import psycopg
import pytest
from itsdangerous import URLSafeTimedSerializer
from werkzeug.security import check_password_hash, generate_password_hash

import db
import email_service
import password_reset
from support.mailbox import MailServer, certificate

OLD, NEW = "Str0ng-Passw0rd!", "Br4nd-New-Passw0rd#"
OLD_HASH = generate_password_hash(OLD)
SITE = "https://planner.example.com"


@pytest.fixture(autouse=True)
def limits_start_fresh(sql):
    sql("DELETE FROM auth_throttle")


@pytest.fixture(scope="module")
def cert(tmp_path_factory):
    return certificate(tmp_path_factory.mktemp("cert"))


@pytest.fixture
def smtp(monkeypatch):
    """``smtp(server)``: the app sends its mail there."""
    def use(server):
        for name, value in {"SMTP_HOST": "localhost", "SMTP_PORT": str(server.port), "SMTP_USER": server.login[0], "SMTP_PASS": server.login[1],
                            "EMAIL_FROM": "Syllabix <hello@example.com>", "APP_BASE_URL": SITE}.items():
            monkeypatch.setenv(name, value)
        return server
    return use


@pytest.fixture
def outbox(cert, smtp, monkeypatch):
    """What the app has mailed."""
    monkeypatch.setenv("SSL_CERT_FILE", cert)                   # trust the server's certificate
    with MailServer(cert) as server:
        yield smtp(server).mails


@pytest.fixture
def account(make_user):
    """``account()`` -> (id, address) of a new student whose password is OLD."""
    def make(**cols):
        address = f"{uuid.uuid4().hex[:12]}@school.edu"
        return make_user(email=address, password_hash=OLD_HASH, **cols), address
    return make


def browser(app):
    c = app.test_client()
    c.get("/login")
    return c


def post(c, path, data, ip="10.1.1.1", script=True):
    with c.session_transaction() as s:
        headers = {"X-CSRF-Token": s["csrf_token"], "X-Forwarded-For": ip}
    return c.post(path, data=data, headers={**headers, **({"X-Requested-With": "XMLHttpRequest"} if script else {})})


def token_in(mail):
    """The token of the link, which has to be the same in both versions of the mail."""
    found = {re.search(rf"{re.escape(SITE)}/reset-password/([\w-]+)", mail.message.get_body((kind,)).get_content())[1] for kind in ("plain", "html")}
    assert len(found) == 1
    return found.pop()


def issue(address):
    with db.get_pool().connection() as conn:
        return password_reset.issue(conn, address)


def signs_in(app, address, password):
    return post(browser(app), "/login", {"email": address, "password": password}, ip=f"10.2.{uuid.uuid4().int % 250}.1").status_code == 200


# --------------------------------------------------------------------------- the whole way
def test_from_the_forgotten_password_to_a_new_one(app, account, outbox, sql):
    uid, address = account(email_verified=False)
    c = browser(app)
    assert 'href="/forgot-password"' in c.get("/login").get_data(as_text=True)
    page = c.get("/forgot-password")
    assert page.status_code == 200 and 'name="csrf_token"' in page.get_data(as_text=True)
    sent = post(c, "/forgot-password", {"email": f"  {address.upper()} "}, script=False)
    assert sent.status_code == 200 and "expires in 30 minutes" in sent.get_data(as_text=True)

    [mail] = outbox
    assert mail.encrypted and mail.signed_in and mail.message["To"] == address and mail.message["From"] == "Syllabix <hello@example.com>"
    assert mail.message["Subject"] == "Reset your Syllabix password" and mail.message["Message-ID"].endswith("@example.com>")
    assert "30 minutes" in mail.message.get_body(("plain",)).get_content()
    path = "/reset-password/" + token_in(mail)
    form = c.get(path).get_data(as_text=True)
    assert all(f'name="{field}" type="password"' in form for field in ("password", "confirm_password")) and 'name="csrf_token"' in form
    assert signs_in(app, address, OLD)                                                  # looking at the page changes nothing

    done = post(c, path, {"password": NEW, "confirm_password": NEW}, script=False)
    assert done.status_code == 200 and "Password updated" in done.get_data(as_text=True)
    assert signs_in(app, address, NEW) and not signs_in(app, address, OLD)
    assert sql.scalar("SELECT email_verified FROM users WHERE id = %s", uid) is True    # the link proved the address


# --------------------------------------------------------------------------- the same answer for everybody
@pytest.mark.parametrize("script", [True, False], ids=["script", "form"])
def test_nobody_learns_which_addresses_have_an_account(app, account, outbox, script):
    _uid, known = account()
    unknown = f"{uuid.uuid4().hex[:12]}@school.edu"
    answers = []
    for address in (known, unknown):
        r = post(browser(app), "/forgot-password", {"email": address}, script=script)
        body = re.sub(r'(name="csrf_token" value=")[^"]+', r"\1", r.get_data(as_text=True).replace(address, "ADDRESS"))
        answers.append((r.status_code, body, sorted((k, v) for k, v in r.headers if k != "Set-Cookie")))
    assert answers[0] == answers[1] and answers[0][0] == 200 and len(outbox) == 1


def test_trouble_behind_the_scenes_does_not_tell_either(app, account, outbox, monkeypatch, caplog):
    def answer(address, ip):
        r = post(browser(app), "/forgot-password", {"email": address}, ip=ip)
        return r.status_code, r.get_json()
    _uid, address = account()
    fine = answer(address, "10.3.0.1")
    monkeypatch.setenv("SMTP_PASS", "wrong")
    assert answer(address, "10.3.0.2") == fine and "SMTPAuthenticationError 535" in caplog.text
    monkeypatch.setattr(password_reset, "_digest", lambda token: None)                  # NOT NULL: can't be stored
    assert answer(address, "10.3.0.3") == fine and "'password-reset' failed: NotNullViolation" in caplog.text
    assert len(outbox) == 1


def test_the_answer_comes_before_anybody_looks_for_the_account(app, account, outbox, monkeypatch):
    """So its time can't tell either."""
    may_look, looked = threading.Event(), []
    monkeypatch.setattr(password_reset, "issue", lambda *args, real=password_reset.issue: may_look.wait(20) and looked.append(real(*args)) or looked[-1])
    monkeypatch.delenv("EMAIL_SEND_SYNC")
    _uid, address = account()
    assert post(browser(app), "/forgot-password", {"email": address}).status_code == 200 and looked == []
    may_look.set()
    email_service.wait_for_pending()
    assert [token_in(mail) for mail in outbox] == looked and len(looked) == 1


# --------------------------------------------------------------------------- what is stored and logged
def test_the_database_has_only_the_hash(app, account, outbox, sql):
    uid, address = account()
    post(browser(app), "/forgot-password", {"email": address})
    token = token_in(outbox[0])
    row = sql.one("SELECT *, expires_at - created_at AS lifetime FROM password_reset_tokens WHERE user_id = %s", uid)
    assert row["token_hash"] == hashlib.sha256(token.encode()).hexdigest() and len(token) == 43
    assert row["lifetime"] == password_reset.LIFETIME and row["used_at"] is None and row["expires_at"].tzinfo is not None
    tables = [r["tablename"] for r in sql("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")]
    assert "password_reset_tokens" in tables
    assert [t for t in tables if sql.scalar(f'SELECT count(*) FROM "{t}" AS t WHERE strpos(t::text, %s) > 0', token)] == []


def test_no_log_line_has_a_token_or_the_mail_password(app, account, outbox, sql, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(email_service, "_warned_unconfigured", False)
    tokens = []
    monkeypatch.setattr(password_reset.secrets, "token_urlsafe", lambda n, real=password_reset.secrets.token_urlsafe: tokens.append(real(n)) or tokens[-1])
    _uid, address = account()
    for i, change in enumerate(({}, {"SMTP_PASS": "wr0ng-s3cret"}, {"SMTP_HOST": ""}, {"FLASK_ENV": "production", "APP_BASE_URL": ""})):
        for name, value in change.items():
            monkeypatch.setenv(name, value)
        post(browser(app), "/forgot-password", {"email": address}, ip=f"10.4.0.{i}")
        sql("DELETE FROM auth_throttle")
    post(browser(app), "/reset-password/" + token_in(outbox[0]), {"password": NEW})
    assert len(outbox) == 1 and "535" in caplog.text and "Email is not configured" in caplog.text and "Set APP_BASE_URL" in caplog.text
    everything = "\n".join(logging.Formatter("%(name)s %(message)s").format(r) for r in caplog.records)
    assert not re.search(r"/reset-password/[\w-]", everything) and "s3cret" not in everything
    assert [t for t in tokens if t in everything] == []


def test_the_development_servers_log_hides_the_token(app, caplog):
    logging.getLogger("werkzeug").warning('%s - "%s" %s -', "127.0.0.1", "GET /reset-password/s3cret-t0ken?x=1 HTTP/1.1", 200)
    assert '127.0.0.1 - "GET /reset-password/...?x=1 HTTP/1.1" 200 -' in caplog.text and "s3cret" not in caplog.text


# --------------------------------------------------------------------------- links that don't work
def test_an_expired_link(app, account, sql):
    uid, address = account()
    token = issue(address)
    sql("UPDATE password_reset_tokens SET expires_at = now() WHERE user_id = %s", uid)
    c = browser(app)
    page = c.get(f"/reset-password/{token}")
    assert page.status_code == 410 and "last 30 minutes" in page.get_data(as_text=True) and 'href="/forgot-password"' in page.get_data(as_text=True)
    r = post(c, f"/reset-password/{token}", {"password": NEW})
    assert (r.status_code, r.get_json()["code"]) == (410, "TOKEN_EXPIRED")
    with db.get_pool().connection() as conn:                                            # it expired while the form was open
        assert password_reset.redeem(conn, uid, token, "x") is False
    assert signs_in(app, address, OLD)


def test_changed_used_and_made_up_links(app, account, sql):
    uid, address = account()
    token = issue(address)
    assert post(browser(app), f"/reset-password/{token}", {"password": NEW}).status_code == 200
    other = issue(address)
    signed_link_from_before = URLSafeTimedSerializer(app.secret_key, salt="smartplanner-password-reset-v1").dumps({"uid": uid, "fp": "x" * 20})
    stored = sql.scalar("SELECT token_hash FROM password_reset_tokens WHERE user_id = %s AND used_at IS NULL", uid)
    c = browser(app)
    for i, bad in enumerate((token, other[:-1] + ("A" if other[-1] != "A" else "B"), other.swapcase(), other + "=", stored, signed_link_from_before,
                             "%00", "%ff%fe", "🙂", "x" * 5000)):
        page, r = c.get(f"/reset-password/{bad}"), post(c, f"/reset-password/{bad}", {"password": OLD}, ip=f"10.5.0.{i}")
        assert page.status_code == 400 and "This link isn’t valid" in page.get_data(as_text=True) and 'href="/forgot-password"' in page.get_data(as_text=True)
        assert (r.status_code, r.get_json()["code"]) == (400, "TOKEN_INVALID"), bad[:60]
    assert signs_in(app, address, NEW)


def test_a_reset_withdraws_the_other_links_of_this_account_only(app, account):
    mine, theirs = account()[1], account()[1]
    first, second, stranger = issue(mine), issue(mine), issue(theirs)
    c = browser(app)
    assert [c.get(f"/reset-password/{t}").status_code for t in (first, second, stranger)] == [200, 200, 200]
    assert post(c, f"/reset-password/{second}", {"password": NEW}).status_code == 200
    assert [c.get(f"/reset-password/{t}").status_code for t in (first, second, stranger)] == [400, 400, 200]


@pytest.mark.parametrize("url, change", [
    ("/api/settings/password", lambda: {"current_password": OLD, "new_password": NEW, "confirm_password": NEW}),
    ("/api/settings", lambda: {"changes": {"email": f"{uuid.uuid4().hex[:12]}@school.edu"}, "password": OLD}),
], ids=["password", "address"])
def test_a_change_in_the_settings_withdraws_the_links(app, account, login, url, change):
    """A link that went to the old address must not open the account to whoever reads mail there."""
    uid, address = account()
    token, c = issue(address), login(uid)
    assert c.post("/api/settings", json={"changes": {"display_name": "Ada"}}).status_code == 200
    assert app.test_client().get(f"/reset-password/{token}").status_code == 200         # nothing to do with it
    assert c.post(url, json=change()).status_code == 200
    assert app.test_client().get(f"/reset-password/{token}").status_code == 400


# --------------------------------------------------------------------------- the new password
def test_every_browser_is_signed_out(app, account, login):
    uid, address = account()
    here = login(uid)
    there = here.other_device()
    stranger = login(account()[0])
    assert post(here.raw, f"/reset-password/{issue(address)}", {"password": NEW}).status_code == 200
    assert [c.get("/api/settings").status_code for c in (here, there, stranger)] == [401, 401, 200]


@pytest.mark.parametrize("weak", ["", "Sh0rt-pass!", "no-upper-case-1", "NO-LOWER-CASE-1", "No-Digits-Here", "NoSymbolsHere1"])
def test_the_rules_for_a_password_are_those_of_signing_up(app, account, weak):
    _uid, address = account()
    path = f"/reset-password/{issue(address)}"
    c = browser(app)
    refused = post(c, path, {"password": weak, "confirm_password": weak})
    assert refused.status_code == 400 and signs_in(app, address, OLD)
    if weak:                                                                            # signing up says "fill in all fields" instead
        sign_up = post(browser(app), "/signup", {"email": f"new-{address}", "password": weak, "confirm_password": weak})
        assert sign_up.get_json() == refused.get_json()
    assert post(c, path, {"password": NEW, "confirm_password": NEW}).status_code == 200  # the link has not been used up


def test_both_passwords_have_to_match(app, account):
    _uid, address = account()
    path = f"/reset-password/{issue(address)}"
    c = browser(app)
    page = post(c, path, {"password": NEW, "confirm_password": NEW + "x"}, script=False)
    assert page.status_code == 400 and "Passwords do not match." in page.get_data(as_text=True) and 'name="confirm_password"' in page.get_data(as_text=True)
    assert signs_in(app, address, OLD) and c.get(path).status_code == 200


def test_the_forms_need_a_csrf_token(app, account):
    uid, address = account()
    c = browser(app)
    for path in ("/forgot-password", f"/reset-password/{issue(address)}"):
        r = c.post(path, data={"email": address, "password": NEW}, headers={"X-Requested-With": "XMLHttpRequest"})
        assert (r.status_code, r.get_json()["code"]) == (403, "CSRF_FAILED")
    assert signs_in(app, address, OLD)


# --------------------------------------------------------------------------- at the same time
@pytest.mark.parametrize("same_token", [True, False], ids=["one link twice", "two links"])
def test_only_one_of_two_simultaneous_resets_counts(app, account, sql, at_once, meet, same_token):
    """Both have seen a valid token before either goes on."""
    uid, address = account()
    tokens = [issue(address)] * 2 if same_token else [issue(address), issue(address)]
    meet(password_reset, "find")
    passwords, browsers = [NEW + "1", NEW + "2"], [browser(app), browser(app)]
    answers = at_once(*(lambda c=c, t=t, p=p: post(c, f"/reset-password/{t}", {"password": p}).status_code
                        for c, t, p in zip(browsers, tokens, passwords)))
    assert sorted(answers) == [200, 400]
    row = sql.one("SELECT password_hash, session_version FROM users WHERE id = %s", uid)
    assert check_password_hash(row["password_hash"], passwords[answers.index(200)]) and row["session_version"] == 1
    assert sql.scalar("SELECT count(*) FROM password_reset_tokens WHERE user_id = %s AND used_at IS NULL", uid) == 0


def test_a_failure_half_way_changes_nothing(app, account, sql, monkeypatch):
    uid, address = account()
    token = issue(address)
    monkeypatch.setattr(password_reset, "withdraw", lambda conn, user_id: conn.execute("SELECT 1 / 0"))
    with pytest.raises(psycopg.errors.DivisionByZero), db.get_pool().connection() as conn:
        password_reset.redeem(conn, uid, token, "x")
    assert signs_in(app, address, OLD) and app.test_client().get(f"/reset-password/{token}").status_code == 200


@pytest.fixture
def during_a_change_of_address(sql, at_once):
    """Run ``work`` while the settings are changing the address: it starts, has to wait, and only then the change goes on."""
    def run(uid, address, work):
        with db.get_pool().connection() as settings:
            settings.execute("UPDATE users SET email = %s WHERE id = %s", (f"new-{address}", uid))

            def finish_the_change():
                for _ in range(5000):
                    if sql.scalar("""SELECT count(*) FROM pg_stat_activity
                                      WHERE datname = current_database() AND wait_event_type = 'Lock'"""):
                        break
                else:
                    pytest.fail("nobody waits for the change")
                password_reset.withdraw(settings, uid)
                settings.commit()
            return at_once(work, finish_the_change)[0]
    return run


def test_a_request_during_a_change_of_address_gets_no_link(account, sql, during_a_change_of_address):
    """When it is its turn, this address is nobody's any more."""
    uid, address = account()
    assert during_a_change_of_address(uid, address, lambda: issue(address)) is None
    assert sql.scalar("SELECT count(*) FROM password_reset_tokens WHERE user_id = %s", uid) == 0


def test_a_reset_during_a_change_of_address_comes_too_late(account, sql, during_a_change_of_address):
    """...and the two don't wait for each other for ever (PostgreSQL would end one of them with an error)."""
    uid, address = account()
    token = issue(address)

    def redeem():
        with db.get_pool().connection() as conn:
            return password_reset.redeem(conn, uid, token, "x")
    assert during_a_change_of_address(uid, address, redeem) is False
    assert sql.one("SELECT password_hash, session_version FROM users WHERE id = %s", uid) == {"password_hash": OLD_HASH, "session_version": 0}


# --------------------------------------------------------------------------- limits, headers, cleaning up
def test_new_passwords_are_limited_per_ip_and_per_account(app, account):
    _uid, address = account()
    path, c = f"/reset-password/{issue(address)}", browser(app)
    assert [post(c, "/reset-password/guess", {"password": NEW}).status_code for _ in range(11)] == [400] * 10 + [429]
    assert [post(c, path, {"password": "weak"}, ip=f"10.6.0.{i}").status_code for i in range(11)] == [400] * 10 + [429]
    late = post(c, path, {"password": NEW}, ip="10.6.0.99")
    assert late.status_code == 429 and int(late.headers["Retry-After"]) > 0


def test_the_address_of_the_page_is_not_passed_on(app, account):
    _uid, address = account()
    token, c = issue(address), browser(app)
    answers = [c.get(f"/reset-password/{token}"), c.get("/reset-password/nonsense"), post(c, f"/reset-password/{token}", {"password": "weak"}),
               c.post(f"/reset-password/{token}")]
    assert [r.status_code for r in answers] == [200, 400, 400, 302]
    assert {r.headers["Referrer-Policy"] for r in answers} == {"no-referrer"}
    assert c.get("/forgot-password").headers["Referrer-Policy"] == "strict-origin-when-cross-origin"


def test_old_tokens_are_removed_with_the_next_request(account, sql):
    (uid, address), (other, _address) = account(), account()
    issue(address)
    issue(_address)
    sql("UPDATE password_reset_tokens SET created_at = created_at - interval '25 hours' WHERE user_id IN (%s, %s)", uid, other)
    issue(address)
    assert [sql.scalar("SELECT count(*) FROM password_reset_tokens WHERE user_id = %s", u) for u in (uid, other)] == [1, 1]
    sql("DELETE FROM users WHERE id = %s", other)                                       # an account takes its tokens along
    assert sql.scalar("SELECT count(*) FROM password_reset_tokens WHERE user_id = %s", other) == 0


# --------------------------------------------------------------------------- mail by SMTP
def test_nothing_goes_to_a_server_that_could_be_somebody_else(app, account, smtp, cert, monkeypatch, caplog):
    """No password and no link without encryption, nor with a certificate that nobody vouches for."""
    _uid, address = account()
    for ip, server, reason in (("10.7.0.1", MailServer(), "SMTPNotSupportedError"), ("10.7.0.2", MailServer(cert), "SSLCertVerificationError")):
        with server:
            smtp(server)
            assert post(browser(app), "/forgot-password", {"email": address}, ip=ip).status_code == 200
        assert server.mails == [] and "AUTH" not in server.commands and reason in caplog.text


def test_a_mail_catcher_on_the_own_computer_needs_neither_password_nor_encryption(app, account, smtp, monkeypatch):
    _uid, address = account()
    with MailServer() as server:
        smtp(server)
        monkeypatch.setenv("SMTP_USER", "")
        post(browser(app), "/forgot-password", {"email": address})
    assert len(server.mails) == 1 and token_in(server.mails[0])


def test_the_other_mails_take_the_same_way(app, outbox, resend_fake):
    """The long address for unsubscribing has to arrive in one piece, and Resend is not asked for anything."""
    c = browser(app)
    r = post(c, "/api/newsletter", {"email": f"{uuid.uuid4().hex[:12]}@school.edu"})
    assert r.status_code == 200 and len(outbox) == 1
    link = re.search(rf"{re.escape(SITE)}/unsubscribe/[\w.-]+", outbox[0].message.get_body(("plain",)).get_content())[0]
    assert f"List-Unsubscribe: <{link}>\r\n".encode() in outbox[0].raw and max(map(len, outbox[0].raw.split(b"\r\n"))) < 998
    assert resend_fake.emails == resend_fake.contacts == resend_fake.updates == []

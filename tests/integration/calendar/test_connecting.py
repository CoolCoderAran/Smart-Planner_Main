"""Connecting a calendar, and every way that can end: not set up on this server, cancelled, expired, a server that
answers nonsense, permission withheld. Then the small routes around a connection, and calendar files that are too large."""
import io
import json
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest
import requests

import calendar_engine as eng
import db
from calendar_providers import base, google, ics, microsoft
from support.calendar_fakes import vcal, vevent
from support.clock import days_ahead
from support.fakes import FakeResp

SCOPES = {"google": google.SCOPES, "microsoft": microsoft.SCOPES}
ERROR = {"google": "gcal_error", "microsoft": "outlook_error"}


@pytest.fixture(params=["google", "microsoft"])
def sign_in(request, client, monkeypatch, sql):
    """``sign_in.returns("code=abc")``: the student comes back from Google or Microsoft with this. ``sign_in.answer`` is
    what their server then says to our question for a token."""
    for name in ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "MS_CLIENT_ID", "MS_CLIENT_SECRET"):
        monkeypatch.setenv(name, "x")
    s = SimpleNamespace(name=request.param, client=client, asked=[], answer=FakeResp(200, {
        "access_token": "access", "refresh_token": "refresh", "expires_in": 3600, "scope": SCOPES[request.param]}))

    def server(method, url, data=None, **_kw):
        s.asked.append((url, data))
        if data is not None:
            if isinstance(s.answer, Exception):
                raise s.answer
            return s.answer
        if url.endswith(("/calendars/primary", "/me")):
            return FakeResp(200, {"id": "ada@example.com", "mail": None, "userPrincipalName": "ada@example.com"})
        return FakeResp(200, {"items": [], "value": []})
    monkeypatch.setattr(base.http, "request", server)

    def returns(query, state=None):
        there = client.raw.get(f"/api/calendar/{s.name}/connect").headers["Location"]
        s.request = parse_qs(urlparse(there).query)
        return client.raw.get(f"/api/calendar/{s.name}/callback?state={state or s.request['state'][0]}&{query}")
    s.returns = returns
    s.connections = lambda: sql("SELECT * FROM calendar_connections WHERE user_id = %s", client.user_id)
    return s


def test_the_calendar_is_connected_and_named_after_the_account(sign_in):
    r = sign_in.returns("code=abc")
    (row,) = sign_in.connections()
    assert r.status_code == 302 and "connected=1" in r.headers["Location"]
    assert (row["provider"], row["account_label"], row["can_write"], row["status"]) == (sign_in.name, "ada@example.com", True, "connected")
    assert row["last_synced_at"]                            # the events are fetched right away
    sent = sign_in.asked[0][1]
    assert sent["code"] == "abc" and sent["grant_type"] == "authorization_code" and sent["redirect_uri"].endswith(f"/{sign_in.name}/callback")
    assert row["access_token_enc"] != "access" and "refresh" not in str(row["refresh_token_enc"])


def test_a_calendar_that_may_only_be_read_is_never_written_to(sign_in):
    sign_in.answer = FakeResp(200, {"access_token": "access", "scope": "calendar.readonly Calendars.Read"})
    sign_in.returns("code=abc")
    (row,) = sign_in.connections()
    assert (row["can_write"], row["is_default_target"]) == (False, False)
    r = sign_in.client.post("/api/calendar/default-target", json={"connection_id": row["id"]})
    assert r.get_json()["code"] == "NOT_WRITABLE"


def test_a_sign_in_that_was_cancelled(sign_in):
    r = sign_in.returns("error=access_denied")
    assert r.status_code == 302 and f"{ERROR[sign_in.name]}=access_denied" in r.headers["Location"]
    assert sign_in.connections() == [] and sign_in.asked == []


@pytest.mark.parametrize("query, state", [("code=abc", "somebody-elses"), ("scope=x", None)])
def test_an_answer_that_does_not_belong_to_our_question(sign_in, query, state):
    r = sign_in.returns(query, state)
    assert r.status_code == 400 and r.get_json()["code"].startswith("OAUTH_") and sign_in.asked == []


def test_a_sign_in_that_took_too_long_or_is_used_twice(sign_in, monkeypatch):
    now = time.time()
    assert sign_in.returns("code=abc").status_code == 302
    again = f"/api/calendar/{sign_in.name}/callback?state={sign_in.request['state'][0]}&code=abc"
    assert sign_in.client.raw.get(again).status_code == 400
    sign_in.client.raw.get(f"/api/calendar/{sign_in.name}/connect")
    with sign_in.client.raw.session_transaction() as s:
        state = s["ms_oauth"]["state"] if sign_in.name == "microsoft" else s["google_oauth_state"]
    monkeypatch.setattr(time, "time", lambda: now + 3600)
    r = sign_in.client.raw.get(f"/api/calendar/{sign_in.name}/callback?state={state}&code=abc")
    assert r.status_code == 400 and r.get_json()["code"] == "OAUTH_STATE_MISMATCH"


@pytest.mark.parametrize("answer, reason", [
    (FakeResp(400, {"error": "invalid_grant"}), "token_exchange_failed"), (FakeResp(503), "token_exchange_failed"),
    (requests.ConnectionError("down"), "token_exchange_failed"), (FakeResp(200, content=b"<html>Welcome to our Wi-Fi</html>"), "token_exchange_failed"),
    (FakeResp(200, []), "token_exchange_failed"), (FakeResp(200, "ok"), "token_exchange_failed"), (FakeResp(200, {}), "missing_access_token"),
], ids=["refused", "busy", "down", "not JSON", "a list", "a text", "no token"])
def test_a_server_that_does_not_give_us_access(sign_in, answer, reason):
    sign_in.answer = answer
    r = sign_in.returns("code=abc")
    assert r.status_code == 302 and f"{ERROR[sign_in.name]}={reason}" in r.headers["Location"] and sign_in.connections() == []


@pytest.mark.parametrize("answer", [FakeResp(403, {"error": {"message": "no"}}), FakeResp(200, []), requests.Timeout()], ids=["refused", "odd", "slow"])
def test_the_name_of_the_account_is_a_nicety(sign_in, monkeypatch, answer):
    server = base.http.request

    def nameless(method, url, **kw):
        if not url.endswith(("/calendars/primary", "/me")):
            return server(method, url, **kw)
        if isinstance(answer, Exception):
            raise answer
        return answer
    monkeypatch.setattr(base.http, "request", nameless)
    assert sign_in.returns("code=abc").status_code == 302 and sign_in.connections()[0]["account_label"] == ""


def test_a_service_that_is_not_set_up_on_this_server(client, monkeypatch):
    for name in ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "MS_CLIENT_ID", "MS_CLIENT_SECRET"):
        monkeypatch.delenv(name, raising=False)
    for service, code in (("google", "GOOGLE_NOT_CONFIGURED"), ("microsoft", "MS_NOT_CONFIGURED")):
        for step in ("connect", "callback?code=abc&state=x"):
            r = client.get(f"/api/calendar/{service}/{step}")
            assert (r.status_code, r.get_json()["code"]) == (503, code)
    listed = client.get("/api/calendar/connections").get_json()
    assert {p["id"]: p["configured"] for p in listed["providers"]} == {"google": False, "microsoft": False, "apple": True, "ics": True} and listed["connections"] == []


# --------------------------------------------------------------------------- Google's own buttons (older pages still use them)
@pytest.fixture
def google_connected(client, app, monkeypatch):
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "x")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "x")
    with app.app_context():
        eng.create_connection(db.get_db(), client.user_id, "google", "primary", display_name="Google", access_token="access",
                              refresh_token="refresh", expires_in=3600, scope=google.SCOPES, can_write=True)
    return client


def test_google_sync_reports_what_happened(client, google_connected, monkeypatch):
    lab = {"id": "lab-1", "summary": "Lab", "etag": "1", "start": {"dateTime": days_ahead(2).replace(" ", "T") + "Z"},
           "end": {"dateTime": days_ahead(2, "11:00").replace(" ", "T") + "Z"}}
    monkeypatch.setattr(base.http, "request", lambda *a, **kw: FakeResp(200, {"items": [lab], "nextSyncToken": "t"}))
    assert client.post("/api/calendar/google/sync").get_json() == {"message": "Google Calendar synced.", "pulled": 1, "exported": 0,
                                                                   "deleted": 0, "conflicts": 0}
    (google,) = client.get("/api/calendar/connections").get_json()["connections"]
    assert google["can_write"] and google["status"] == "connected" and google["last_synced_at"]
    monkeypatch.setattr(base.http, "request", lambda *a, **kw: FakeResp(503))
    r = client.post("/api/calendar/google/sync")
    assert (r.status_code, r.get_json()["code"], r.get_json()["needs_reauth"]) == (502, "SYNC_FAILED", False)
    assert "Google is busy" in r.get_json()["error"]


def test_google_sync_without_a_connection(client):
    r = client.post("/api/calendar/google/sync")
    assert (r.status_code, r.get_json()["code"]) == (400, "GOOGLE_NOT_CONNECTED")


# --------------------------------------------------------------------------- iCloud
def test_icloud_that_is_busy_empty_or_asked_too_often(client, monkeypatch):
    body = {"apple_id": "ada@icloud.com", "app_password": "abcd-efgh-ijkl-mnop"}

    def connect(discover):
        monkeypatch.setattr("calendar_providers.apple.discover", discover)
        r = client.post("/api/calendar/apple/connect", json=body)
        return r.status_code, r.get_json().get("code")

    def busy(*_args):
        raise base.ProviderError("iCloud is busy right now for ada@icloud.com.", "rate_limited", retryable=True, status=503)
    assert connect(busy) == (502, "APPLE_RATE_LIMITED") and connect(lambda *_args: []) == (400, "APPLE_NO_CALENDARS")
    assert "ada@icloud.com" not in client.post("/api/calendar/apple/connect", json=body).get_data(as_text=True)
    answers = [connect(lambda *_args: []) for _ in range(8)]
    assert answers[-1] == (429, "RATE_LIMITED")


# --------------------------------------------------------------------------- the routes around a connection
def test_a_connection_that_does_not_exist(client):
    for method, path, body in (("patch", "/api/calendar/connections/999999", {"visible": False}), ("delete", "/api/calendar/connections/999999", None),
                               ("post", "/api/calendar/connections/999999/sync", {}), ("post", "/api/intelligence/calendars/999999", {"is_hidden": True})):
        r = getattr(client, method)(path, **({"json": body} if body is not None else {}))
        assert r.status_code == 404 and "Calendar not found" in r.get_json()["error"], path


@pytest.mark.parametrize("target", ["1", True, 1.5, [1]])
def test_the_target_for_new_events_is_a_number(client, target):
    r = client.post("/api/calendar/default-target", json={"connection_id": target})
    assert (r.status_code, r.get_json()["code"]) == (400, "BAD_REQUEST")


def test_hiding_a_calendar_takes_it_out_of_the_plan_and_back(client, sql, seed):
    cid = sql.insert("calendar_connections", user_id=client.user_id, provider="ics", display_name="Canvas")
    seed.event(client.user_id, "Lecture", days_ahead(1, "10:00"), days_ahead(1, "11:00"), source="calendar", connection_id=cid)

    def listed():
        return client.get("/api/intelligence/calendars").get_json()["calendars"]
    assert listed() == [{"id": cid, "provider": "ics", "name": "Canvas", "is_hidden": False, "events": 1}]
    for hidden in (True, False):
        r = client.post(f"/api/intelligence/calendars/{cid}", json={"is_hidden": hidden})
        assert r.get_json() == {"success": True, "id": cid, "is_hidden": hidden} and listed()[0]["is_hidden"] is hidden
    assert client.post(f"/api/intelligence/calendars/{cid}", json={}).status_code == 400


# --------------------------------------------------------------------------- calendar files
def test_a_calendar_file_that_is_too_large(client):
    url, limit = "/api/calendar/ics/import", ics.MAX_ICS_BYTES
    whole = client.post(url, json={}, environ_overrides={"CONTENT_LENGTH": str(7 * 1024 * 1024)})            # refused unread
    upload = client.raw.post(url, data={"file": (io.BytesIO(b"x" * (limit + 1)), "big.ics")}, headers={"X-CSRF-Token": client.csrf},
                             content_type="multipart/form-data")
    text = json.dumps({"text": "ä" * (limit // 2 + 1)}, ensure_ascii=False).encode()                        # in bytes, not in letters
    pasted = client.raw.post(url, data=text, headers={"X-CSRF-Token": client.csrf}, content_type="application/json")
    assert [(r.status_code, r.get_json()["code"]) for r in (whole, upload, pasted)] == [(413, "TOO_LARGE")] * 3


def test_following_a_link_that_does_not_work_says_why(client, monkeypatch, sql):
    monkeypatch.setenv("ICS_ALLOW_PRIVATE_HOSTS", "1")
    monkeypatch.setattr(base.http, "request", lambda *a, **kw: FakeResp(404))
    r = client.post("/api/calendar/ics/import", json={"url": "https://school.example/typo.ics", "subscribe": True, "name": "School"})
    assert (r.status_code, r.get_json()["code"]) == (400, "ICS_FETCH_FAILED") and "wasn’t found" in r.get_json()["error"]
    assert sql.scalar("SELECT status FROM calendar_connections WHERE user_id = %s", client.user_id) == "error"        # it can be tried again


def test_the_private_link_is_shown_again_with_when_it_was_last_used(client, anon):
    link = client.post("/api/calendar/subscription/enable").get_json()["url"]
    before = client.get("/api/calendar/subscription").get_json()
    assert (before["enabled"], before["url"], before["last_accessed_at"]) == (True, link, None)
    assert anon.get(urlparse(link).path).status_code == 200
    after = client.get("/api/calendar/subscription").get_json()
    assert after["url"] == link and after["last_accessed_at"].endswith("Z")


def test_importing_and_guessing_feed_addresses_is_limited(client, anon):
    text = vcal(vevent("a@x", "Lab", "20300106T100000Z", "20300106T110000Z"))
    answers = [client.post("/api/calendar/ics/import", json={"text": text}).status_code for _ in range(21)]
    assert set(answers[:20]) == {201} and answers[20] == 429
    guesses = [anon.get(f"/calendar/feed/guess-{n}.ics", environ_base={"REMOTE_ADDR": "203.0.113.9"}) for n in range(61)]
    assert {r.status_code for r in guesses[:60]} == {404} and guesses[60].status_code == 429 and guesses[60].headers["Retry-After"] == "3600"
    assert anon.get("/calendar/feed/guess.ics", environ_base={"REMOTE_ADDR": "203.0.113.10"}).status_code == 404       # somebody else


# --------------------------------------------------------------------------- an encryption key that isn't one
NOT_KEYS = ["5f" * 32, '"MDEyMzQ1Njc4OTAxMjM0NTY3ODkwMTIzNDU2Nzg5MDE="', "a-word"]            # from secrets.token_hex, a right one in quotes


@pytest.mark.parametrize("key", NOT_KEYS)
def test_with_a_wrong_key_nobody_is_sent_to_log_in(sign_in, monkeypatch, caplog, key):
    """It used to be found out after the login at Google or Microsoft, with {"code": "UNEXPECTED_ERROR"} on an empty page."""
    monkeypatch.setenv("CALENDAR_ENCRYPTION_KEY", key)
    r = sign_in.client.raw.get(f"/api/calendar/{sign_in.name}/connect")
    assert (r.status_code, r.headers["Location"]) == (302, "/calendar?calendar_error=1")
    assert "CALENDAR_ENCRYPTION_KEY" in caplog.text and key not in caplog.text                   # the owner reads what to do; the value stays secret


def test_a_key_that_went_wrong_during_the_login_leads_back_to_the_calendar(sign_in, monkeypatch):
    there = sign_in.client.raw.get(f"/api/calendar/{sign_in.name}/connect").headers["Location"]
    monkeypatch.setenv("CALENDAR_ENCRYPTION_KEY", "a-word")
    r = sign_in.client.raw.get(f"/api/calendar/{sign_in.name}/callback?code=abc&state={parse_qs(urlparse(there).query)['state'][0]}")
    assert r.headers["Location"] == "/calendar?calendar_error=1" and sign_in.connections() == []


def test_scripts_get_a_sentence_too_and_the_log_has_it_from_the_start(client, app, monkeypatch):
    monkeypatch.setenv("CALENDAR_ENCRYPTION_KEY", "a-word")
    answer = client.post("/api/calendar/subscription/enable")
    assert answer.status_code == 503 and answer.get_json()["code"] == "CALENDARS_NOT_READY" and "KEY" not in answer.get_json()["error"]
    result = app.test_cli_runner().invoke(args=["init-db"])
    assert result.exit_code == 0 and "WARNING: CALENDAR_ENCRYPTION_KEY" in result.output

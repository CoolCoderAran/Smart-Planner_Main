"""Calendar providers without a network or database: free/busy mapping from Google, Outlook and
ICS, the Outlook OAuth URL (PKCE, scopes) and setup hints, renewing the sign-in at Google and
Outlook, the SSRF guard for ICS URLs, ICS parsing of hostile files, feed generation, and
encryption at rest (secret_box)."""
import random
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import parse_qs, urljoin, urlparse
from zoneinfo import ZoneInfo

import icalendar
import pytest
import requests
from cryptography.fernet import Fernet

import auth
import calendar_engine as eng
import calendar_providers
import secret_box
from calendar_providers import apple, google, ics, microsoft
from calendar_providers.base import Connection, ProviderError, Window, http
from support.calendar_fakes import multistatus, prop, vcal, vevent
from support.fakes import FakeResp

JUNE = Window(datetime(2030, 6, 1, tzinfo=timezone.utc), datetime(2030, 6, 30, tzinfo=timezone.utc))


# --------------------------------------------------------------------------- free / busy
def test_google_transparency_maps_to_free_and_omitted_means_busy():
    free = google._to_remote({"id": "h1", "summary": "Holiday", "start": {"date": "2030-06-03"},
                              "end": {"date": "2030-06-04"}, "transparency": "transparent", "etag": "x"})
    busy = google._to_remote({"id": "m1", "summary": "Meeting", "start": {"dateTime": "2030-06-03T15:00:00Z"},
                              "end": {"dateTime": "2030-06-03T16:00:00Z"}, "etag": "y"})
    assert (free.transparency, busy.transparency) == ("transparent", "opaque")


def test_outlook_show_as_free_is_free_and_tentative_is_busy():
    free = microsoft._to_remote({"id": "o1", "subject": "Birthday", "isAllDay": True, "showAs": "free",
                                 "start": {"dateTime": "2030-06-03T00:00:00"}, "end": {"dateTime": "2030-06-04T00:00:00"}})
    tentative = microsoft._to_remote({"id": "o2", "subject": "Maybe", "showAs": "tentative",
                                      "start": {"dateTime": "2030-06-03T15:00:00"}, "end": {"dateTime": "2030-06-03T16:00:00"}})
    assert (free.transparency, tentative.transparency) == ("transparent", "opaque")


def test_ics_transp_and_outlook_busy_status_are_honoured_and_default_is_busy():
    text = vcal(vevent("a@t", "Spirit week", "20300603", "20300604", "TRANSP:TRANSPARENT\r\n").replace(
        "DTSTART:20300603", "DTSTART;VALUE=DATE:20300603").replace("DTEND:20300604", "DTEND;VALUE=DATE:20300604"),
        vevent("b@t", "Office hours", "20300603T150000Z", "20300603T160000Z", "X-MICROSOFT-CDO-BUSYSTATUS:FREE\r\n"),
        vevent("c@t", "Class", "20300603T170000Z", "20300603T180000Z"))
    parsed, _skipped = ics.parse_ics(text, timezone.utc, JUNE)
    assert {e.title: e.transparency for e in parsed} == {"Spirit week": "transparent", "Office hours": "transparent",
                                                          "Class": "opaque"}


# --------------------------------------------------------------------------- Outlook OAuth
def test_outlook_needs_both_client_variables_and_a_student_reads_nothing_about_them(monkeypatch):
    for name in ("MS_CLIENT_ID", "MS_CLIENT_SECRET", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET"):
        monkeypatch.delenv(name, raising=False)
    offered = {p["id"]: (p["configured"], p["setup_hint"]) for p in eng.provider_availability()}
    assert offered == {"google": (False, "Not available here yet."), "microsoft": (False, "Not available here yet."),
                       "apple": (True, ""), "ics": (True, "")}
    monkeypatch.setenv("MS_CLIENT_ID", "msid")
    monkeypatch.setenv("MS_CLIENT_SECRET", "mssecret")
    assert {p["id"]: p for p in eng.provider_availability()}["microsoft"]["configured"] is True


def test_outlook_auth_url_uses_pkce_state_and_the_needed_scopes(monkeypatch):
    monkeypatch.setenv("MS_CLIENT_ID", "msid")
    monkeypatch.setenv("MS_CLIENT_SECRET", "mssecret")
    verifier, challenge = auth.pkce_pair()
    url = microsoft.authorization_url("STATE123", "https://sp.example.com/api/calendar/microsoft/callback", challenge)
    qs = parse_qs(urlparse(url).query)
    assert qs["code_challenge_method"] == ["S256"] and qs["state"] == ["STATE123"]
    assert "Calendars.ReadWrite" in qs["scope"][0] and "offline_access" in qs["scope"][0]
    assert "client_secret" not in url and verifier not in url


# --------------------------------------------------------------------------- renewing the sign-in (Google, Outlook)
@pytest.fixture(params=["google", "microsoft"])
def oauth(request, monkeypatch):
    """``oauth.ask(minutes)`` sends one request with an access token that runs out in so many minutes.
    ``oauth.sent``: what arrived at the server, which answers a renewal with ``oauth.renewal``."""
    for name in ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "MS_CLIENT_ID", "MS_CLIENT_SECRET"):
        monkeypatch.setenv(name, "x")
    o = SimpleNamespace(name=request.param, sent=[], saved=[],
                        renewal=FakeResp(200, {"access_token": "new", "expires_in": 3600}))

    def server(method, url, headers=None, data=None, **_kw):
        o.sent.append(headers["Authorization"] if headers else f"renew with {data['refresh_token']}")
        return FakeResp(200, {}) if headers else o.renewal

    def ask(minutes, refresh_token="refresh"):
        expiry = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(minutes=minutes)
        calendar_providers.get_provider(o.name)._request(
            Connection("primary", access_token="old", refresh_token=refresh_token, token_expiry=expiry,
                       save_tokens=lambda *tokens: o.saved.append(tokens)), "GET", "https://calendar.test/events")
    monkeypatch.setattr(http, "request", server)
    o.ask = ask
    return o


def test_an_access_token_is_renewed_shortly_before_it_runs_out(oauth):
    oauth.ask(minutes=5)
    assert oauth.sent == ["Bearer old"] and not oauth.saved
    for minutes in (1, -30):
        oauth.sent.clear()
        oauth.ask(minutes)
        assert oauth.sent == ["renew with refresh", "Bearer new"]
        access, refresh, _expiry, _scope = oauth.saved.pop()
        assert (access, refresh) == ("new", "refresh")                      # the server sent no other refresh token


@pytest.mark.parametrize("status, reason, connect_again, try_later", [
    (400, "invalid_grant", True, False), (401, "invalid_client", True, False), (400, "own reason", True, False),
    (400, "invalid_request", False, False), (429, "invalid_grant", False, True), (503, None, False, True)])
def test_only_a_sign_in_that_was_withdrawn_asks_the_student_to_connect_again(oauth, status, reason, connect_again, try_later):
    if reason == "own reason":
        reason = {"google": "unauthorized_client", "microsoft": "interaction_required"}[oauth.name]
    oauth.renewal = FakeResp(status, reason and {"error": reason})
    with pytest.raises(ProviderError) as e:
        oauth.ask(minutes=-30)
    assert (e.value.needs_reauth, e.value.retryable, e.value.status) == (connect_again, try_later, status)
    assert oauth.name in str(e.value).lower() and ("reconnect" in str(e.value)) == connect_again
    assert oauth.sent == ["renew with refresh"] and not oauth.saved


def test_without_a_refresh_token_nothing_is_sent_and_the_student_connects_again(oauth):
    with pytest.raises(ProviderError) as e:
        oauth.ask(minutes=-30, refresh_token=None)
    assert e.value.needs_reauth and oauth.name in str(e.value).lower() and not oauth.sent


# --------------------------------------------------------------------------- what an answer means
LAB = {"id": 1, "title": "Lab", "description": "", "location": "", "start_time": "2030-06-03 15:00:00", "end_time": "2030-06-03 16:00:00",
       "is_all_day": 0, "external_id": "https://p01-caldav.icloud.com/1/lab.ics", "etag": '"1"', "creation_key": "0" * 32}
SECRET = "ya29.secret-access-token-0123456789"


def google_error(reason, message="No."):
    return {"error": {"errors": [{"reason": reason}], "message": message}}


@pytest.fixture
def push(monkeypatch):
    """``push("google", answer)``: one event is sent there and the server answers with that. Returns the ProviderError."""
    for name in ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "MS_CLIENT_ID", "MS_CLIENT_SECRET"):
        monkeypatch.setenv(name, "x")

    def send(name, answer):
        def server(method, url, **_kw):
            if "token" in url:
                return FakeResp(200, {"access_token": SECRET, "expires_in": 3600})
            if isinstance(answer, Exception):
                raise answer
            return answer
        monkeypatch.setattr(http, "request", server)
        conn = Connection("https://p01-caldav.icloud.com/1/" if name == "apple" else "primary", access_token=SECRET, refresh_token="r",
                          credentials={"username": "ada@icloud.com", "password": "abcd-efgh-ijkl-mnop"})
        with pytest.raises(ProviderError) as info:
            calendar_providers.get_provider(name).push_create(conn, LAB)
        assert SECRET not in str(info.value) and "abcd-efgh" not in str(info.value)
        return info.value
    return send


STOP, LATER, REFUSED = (True, False), (False, True), (False, False)          # connect again / we try again / neither helps


@pytest.mark.parametrize("name, answer, code, then", [
    ("google", FakeResp(401), "reauth", STOP), ("google", FakeResp(403, google_error("insufficientPermissions")), "scope", STOP),
    ("google", FakeResp(403, google_error("userRateLimitExceeded")), "rate_limited", LATER), ("google", FakeResp(403, content=b"<html>"), "scope", STOP),
    ("google", FakeResp(404, google_error("notFound")), "gone", REFUSED), ("google", FakeResp(412), "conflict", REFUSED),
    ("google", FakeResp(429), "rate_limited", LATER), ("google", FakeResp(502, content=b"<html>"), "rate_limited", LATER),
    ("google", FakeResp(400, google_error("invalid", f"Bad start for {SECRET}")), "bad_request", REFUSED),
    ("google", FakeResp(400, {"error": "invalid_request"}), "bad_request", REFUSED), ("google", requests.ConnectTimeout(), "network", LATER),
    ("microsoft", FakeResp(401), "reauth", STOP), ("microsoft", FakeResp(403), "scope", STOP),
    ("microsoft", FakeResp(404), "gone", REFUSED), ("microsoft", FakeResp(400, {"error": {"code": "ErrorItemNotFound"}}), "gone", REFUSED),
    ("microsoft", FakeResp(410), "sync_token_expired", REFUSED), ("microsoft", FakeResp(400, {"error": {"code": "syncStateNotFound"}}), "sync_token_expired", REFUSED),
    ("microsoft", FakeResp(412), "conflict", REFUSED), ("microsoft", FakeResp(429), "rate_limited", LATER),
    ("microsoft", FakeResp(503, content=b"<html>"), "rate_limited", LATER),
    ("microsoft", FakeResp(400, {"error": {"code": "ErrorInvalidRequest", "message": f"Bad start for {SECRET}"}}), "bad_request", REFUSED),
    ("microsoft", FakeResp(400, {"error": "invalid_request"}), "bad_request", REFUSED), ("microsoft", requests.ReadTimeout(), "network", LATER),
    ("apple", FakeResp(401), "auth", STOP), ("apple", FakeResp(403), "forbidden", STOP), ("apple", FakeResp(404), "gone", REFUSED),
    ("apple", FakeResp(409), "conflict", REFUSED), ("apple", FakeResp(412), "conflict", REFUSED), ("apple", FakeResp(503), "rate_limited", LATER),
    ("apple", FakeResp(422), "bad_request", REFUSED), ("apple", requests.ConnectionError(), "network", LATER),
    ("apple", FakeResp(301, headers={"Location": "/1/again"}), "bad_host", REFUSED),
    ("apple", FakeResp(302, headers={"Location": "https://icloud.com.evil.example/"}), "bad_host", REFUSED),
])
def test_every_answer_of_a_calendar_server_has_a_meaning(push, name, answer, code, then):
    error = push(name, answer)
    assert error.code == code and (error.needs_reauth, error.retryable) == then and error.message
    if "Bad start" in error.message:
        assert "[redacted]" in error.message                                        # what the server says is shown, but not our key


def test_an_event_that_is_gone_already_is_as_good_as_deleted(monkeypatch):
    for name in ("google", "microsoft", "apple"):
        monkeypatch.setattr(http, "request", lambda *a, **kw: FakeResp(404))
        provider = calendar_providers.get_provider(name)
        conn = Connection("primary", access_token="a", credentials={"username": "ada@icloud.com", "password": "abcd-efgh-ijkl-mnop"})
        assert provider.push_delete(conn, LAB) is None and provider.fetch(conn, LAB["external_id"]) is None


@pytest.mark.parametrize("name, pages", [
    ("google", [{"items": [{"id": "a", "status": "cancelled"}], "nextPageToken": "p2"}, {"items": [{"id": "b", "status": "cancelled"}], "nextSyncToken": "t"}]),
    ("microsoft", [{"value": [{"id": "a", "@removed": {}}], "@odata.nextLink": "https://graph.microsoft.com/next"},
                   {"value": [{"id": "b", "@removed": {}}], "@odata.deltaLink": "t"}]),
])
def test_a_long_calendar_arrives_page_by_page(monkeypatch, name, pages):
    asked = []

    def server(method, url, params=None, **_kw):
        asked.append((url, dict(params or {})))
        return FakeResp(200, pages[len(asked) - 1])
    monkeypatch.setattr(http, "request", server)
    result = calendar_providers.get_provider(name).pull(Connection("primary", access_token="a"), JUNE)
    assert [e.external_id for e in result.events] == ["a", "b"] and all(e.deleted for e in result.events)
    assert (result.next_sync_token, result.full) == ("t", True)
    assert asked[1][1].get("pageToken") == "p2" if name == "google" else asked[1] == ("https://graph.microsoft.com/next", {})


def test_a_calendar_that_no_longer_exists_is_an_error_not_an_empty_calendar(monkeypatch):
    """An empty one would delete everything that was imported from it."""
    monkeypatch.setattr(http, "request", lambda *a, **kw: FakeResp(404))
    for name in ("google", "microsoft"):
        with pytest.raises(ProviderError) as info:
            calendar_providers.get_provider(name).pull(Connection("school", access_token="a"), JUNE)
        assert info.value.code == "gone"


def test_items_without_a_usable_time_are_left_out():
    for item in ({}, {"start": {}, "end": {}}, {"start": {"dateTime": "soon"}, "end": {"dateTime": "2030-06-03T16:00:00Z"}}):
        assert google._to_remote({"id": "x", **item}).deleted and microsoft._to_remote({"id": "x", **item}).deleted
    assert microsoft._to_remote({"id": "x", "isCancelled": True}).deleted


def test_whole_days_there_and_back():
    day = {"title": "Reading week", "start_time": "2030-06-03", "end_time": "2030-06-03", "is_all_day": 1}                 # no end: one day
    assert google._body(day)["start"] == {"date": "2030-06-03"} and google._body(day)["end"] == {"date": "2030-06-04"}
    outlook = microsoft._body(day)
    assert outlook["isAllDay"] and outlook["end"] == {"dateTime": "2030-06-04T00:00:00", "timeZone": "UTC"}
    back = microsoft._to_remote({"id": "o", **outlook})
    assert (back.start_time, back.end_time, back.is_all_day, back.title) == ("2030-06-03", "2030-06-04", 1, "Reading week")
    back = google._to_remote({"id": "g", **google._body(day)})
    assert (back.start_time, back.end_time, back.is_all_day, back.title) == ("2030-06-03", "2030-06-04", 1, "Reading week")


def test_an_icloud_connection_without_its_password_asks_for_it():
    for credentials in ({}, {"username": "ada@icloud.com"}):
        with pytest.raises(ProviderError) as info:
            calendar_providers.get_provider("apple").pull(Connection("https://p01-caldav.icloud.com/1/", credentials=credentials), JUNE)
        assert info.value.needs_reauth


@pytest.mark.parametrize("answers, code", [
    ([b"<html>not xml"], "bad_response"), ([multistatus("")], "discovery"),
    ([multistatus(prop("/", "<d:current-user-principal><d:href>/1/</d:href></d:current-user-principal>")), multistatus("")], "discovery"),
], ids=["no XML", "no account", "no calendar home"])
def test_icloud_that_answers_without_what_we_need(monkeypatch, answers, code):
    replies = iter(answers)
    monkeypatch.setattr(http, "request", lambda *a, **kw: FakeResp(207, content=next(replies) if isinstance(answers[0], bytes) else next(replies).encode()))
    with pytest.raises(ProviderError) as info:
        apple.discover("ada@icloud.com", "abcd-efgh-ijkl-mnop")
    assert info.value.code == code


def test_icloud_lists_only_calendars_that_can_hold_events(monkeypatch):
    def calendar(href, name="", parts='<c:comp name="VEVENT"/>', kind="<d:collection/><c:calendar/>"):
        return prop(href, f"<d:resourcetype>{kind}</d:resourcetype>{name}" + (
            f"<c:supported-calendar-component-set>{parts}</c:supported-calendar-component-set>" if parts else ""))
    replies = iter([multistatus(prop("/", "<d:current-user-principal><d:href>/1/</d:href></d:current-user-principal>")),
                    multistatus(prop("/1/", "<c:calendar-home-set><d:href>/1/calendars/</d:href></c:calendar-home-set>")),
                    multistatus(calendar("/1/calendars/") + calendar("/1/calendars/home/", "<d:displayname>Home</d:displayname>")
                                + calendar("/1/calendars/old/", parts="") + calendar("/1/calendars/todo/", parts='<c:comp name="VTODO"/>')
                                + calendar("/1/calendars/inbox/", kind="<d:collection/>"))])
    monkeypatch.setattr(http, "request", lambda *a, **kw: FakeResp(207, content=next(replies).encode()))
    found = apple.discover("ada@icloud.com", "abcd-efgh-ijkl-mnop")
    assert [(url.partition(".com")[2], name) for url, name in found] == [("/1/calendars/home/", "Home"), ("/1/calendars/old/", "Calendar")]


def test_an_icloud_server_that_does_not_say_the_new_version_is_asked_for_it(monkeypatch):
    asked = []

    def server(method, url, **_kw):
        asked.append(method)
        return FakeResp(200, content=b"", headers={"ETag": '"7"'} if method == "GET" else {})
    monkeypatch.setattr(http, "request", server)
    conn = Connection("https://p01-caldav.icloud.com/1/", credentials={"username": "ada@icloud.com", "password": "abcd-efgh-ijkl-mnop"})
    assert calendar_providers.get_provider("apple").push_create(conn, LAB).etag == '"7"' and asked == ["PUT", "GET"]


def test_an_icloud_event_loses_what_the_student_deleted_and_keeps_the_rest(monkeypatch):
    kept = "DESCRIPTION:Old notes\r\nLOCATION:Room 4\r\nX-APPLE-TRAVEL:yes\r\n"
    there, sent = vcal(vevent("lab", "Lab", "20300603T150000Z", "20300603T160000Z", kept)), []

    def server(method, url, data=None, **_kw):
        sent.append(data)
        return FakeResp(200, content=there.encode(), headers={"ETag": '"2"'})
    monkeypatch.setattr(http, "request", server)
    conn = Connection("https://p01-caldav.icloud.com/1/", credentials={"username": "ada@icloud.com", "password": "abcd-efgh-ijkl-mnop"})
    provider = calendar_providers.get_provider("apple")
    provider.push_update(conn, {**LAB, "is_all_day": 1, "start_time": "2030-06-05", "end_time": "2030-06-07"})
    event = icalendar.Calendar.from_ical(sent[-1]).walk("VEVENT")[0]
    assert "DESCRIPTION" not in event and "LOCATION" not in event and event["X-APPLE-TRAVEL"] == "yes"
    assert (str(event["DTSTART"].dt), str(event["DTEND"].dt)) == ("2030-06-05", "2030-06-07")
    there = vcal()                                                                  # somebody emptied it
    with pytest.raises(ProviderError) as info:
        provider.push_update(conn, LAB)
    assert info.value.code == "bad_response" and provider.fetch(conn, LAB["external_id"]) is None


def test_providers_list_offers_four_sources_with_setup_hints(monkeypatch):
    for key in ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "MS_CLIENT_ID", "MS_CLIENT_SECRET"):
        monkeypatch.delenv(key, raising=False)
    providers = eng.provider_availability()
    assert [p["id"] for p in providers] == ["google", "microsoft", "apple", "ics"]
    assert all(p["setup_hint"] for p in providers if not p["configured"])


# --------------------------------------------------------------------------- SSRF guard
@pytest.mark.parametrize("url", ["http://127.0.0.1/a.ics", "http://169.254.169.254/latest", "https://user:pw@x.example/a.ics",
                                 "file:///etc/passwd", "https://x.example:22/a.ics", "gopher://x.example/a.ics",
                                 "http://[::1]/a.ics", "http://0.0.0.0/a.ics", "https://10.1.2.3/feed.ics", "",
                                 "http://100.64.0.1/a.ics", "http://[::ffff:10.0.0.5]/a.ics", "http://[::ffff:169.254.169.254]/a.ics",
                                 "http://[2002:a9fe:a9fe::1]/a.ics", "http://[64:ff9b::a9fe:a9fe]/a.ics", "http://[fec0::1]/a.ics",
                                 "http://224.0.0.1/a.ics", "http://x.example:99999/a.ics", "http://[::1", "https://\u2100.com/"])
def test_the_ssrf_guard_blocks_private_odd_and_credentialed_urls(url, monkeypatch):
    monkeypatch.delenv("ICS_ALLOW_PRIVATE_HOSTS", raising=False)
    monkeypatch.setattr(ics.socket, "getaddrinfo", lambda host, port, **kw: [(2, 1, 6, "", ("93.184.216.34", port))])
    with pytest.raises(ProviderError) as info:
        ics.validate_public_url(url)
    assert info.value.code == "bad_url"


def test_a_name_that_cannot_be_looked_up_at_all_is_a_bad_link(monkeypatch):
    monkeypatch.delenv("ICS_ALLOW_PRIVATE_HOSTS", raising=False)
    with pytest.raises(ProviderError) as info:
        ics.validate_public_url(f"https://{'a' * 71}.example/feed.ics")
    assert info.value.code == "bad_url"


def test_a_public_looking_name_that_resolves_to_a_private_ip_is_blocked(monkeypatch):
    monkeypatch.delenv("ICS_ALLOW_PRIVATE_HOSTS", raising=False)
    monkeypatch.setattr(ics.socket, "getaddrinfo", lambda host, port, **kw: [(2, 1, 6, "", ("10.0.0.7", port))])
    with pytest.raises(ProviderError):
        ics.validate_public_url("https://sneaky.example/a.ics")


def test_webcal_is_upgraded_to_https_for_public_hosts(monkeypatch):
    monkeypatch.setattr(ics.socket, "getaddrinfo", lambda host, port, **kw: [(2, 1, 6, "", ("93.184.216.34", port))])
    for scheme in ("webcal", "webcals", "WEBCAL", "https"):
        assert ics.validate_public_url(f" {scheme}://university.example/feed.ics ") == "https://university.example/feed.ics"


@pytest.mark.parametrize("answer, code, later", [
    (FakeResp(401), "auth", False), (FakeResp(403), "auth", False), (FakeResp(404), "not_found", False), (FakeResp(410), "http", False),
    (FakeResp(503), "http", True), (requests.ConnectionError("https://x.example/secret-token.ics"), "network", True),
    (FakeResp(302, headers={"Location": "/secret-token.ics"}), "bad_url", False),
], ids=["login", "expired", "missing", "gone", "busy", "down", "in circles"])
def test_a_calendar_link_that_does_not_lead_to_a_calendar(monkeypatch, answer, code, later):
    monkeypatch.setattr(ics.socket, "getaddrinfo", lambda host, port, **kw: [(2, 1, 6, "", ("93.184.216.34", port))])

    def server(*_args, **_kw):
        if isinstance(answer, Exception):
            raise answer
        return answer
    monkeypatch.setattr(http, "request", server)
    with pytest.raises(ProviderError) as info:
        ics.safe_fetch("https://x.example/secret-token.ics")
    assert (info.value.code, info.value.retryable) == (code, later) and "secret-token" not in info.value.message


@pytest.mark.parametrize("to, reached", [
    ("https://cdn.example/feed.ics", True), ("/2027/feed.ics", True), ("feed2.ics", True), ("//cdn.example/feed.ics", True),
    ("http://169.254.169.254/latest/meta-data", False), ("http://localhost:5432/", False), ("https://inside.example/feed.ics", False),
    ("file:///etc/passwd", False), ("", False),
])
def test_a_redirect_is_followed_but_only_to_public_addresses(monkeypatch, to, reached):
    """The first address is fine, but the server behind it may send us into our own network."""
    monkeypatch.delenv("ICS_ALLOW_PRIVATE_HOSTS", raising=False)
    private = {"169.254.169.254": "169.254.169.254", "localhost": "127.0.0.1", "inside.example": "10.0.0.7"}
    monkeypatch.setattr(ics.socket, "getaddrinfo", lambda host, port, **kw: [(2, 1, 6, "", (private.get(host, "93.184.216.34"), port))])
    asked, start, feed = [], "https://school.example/old/feed.ics", vcal(vevent("a", "Lab", "20300602T100000Z", "20300602T110000Z"))

    def server(_method, url, **_kw):
        asked.append(url)
        return FakeResp(302, headers={"Location": to}) if url == start else FakeResp(200, content=feed.encode())
    monkeypatch.setattr(http, "request", server)
    if reached:
        assert ics.safe_fetch(start) == feed and asked == [start, urljoin(start, to)]
    else:
        with pytest.raises(ProviderError):
            ics.safe_fetch(start)
        assert set(asked) == {start}


def test_a_subscription_without_its_link_says_so():
    with pytest.raises(ProviderError) as info:
        calendar_providers.get_provider("ics").pull(Connection("feed"), JUNE)
    assert info.value.code == "no_source"


def test_responses_over_5_mb_are_refused(monkeypatch):
    from calendar_providers import base
    from support.fakes import FakeResp
    monkeypatch.setattr(ics.socket, "getaddrinfo", lambda host, port, **kw: [(2, 1, 6, "", ("93.184.216.34", port))])
    big = "BEGIN:VCALENDAR\r\n" + "X-JUNK:" + "A" * (6 * 1024 * 1024)
    monkeypatch.setattr(base.http, "request", lambda m, u, **kw: FakeResp(200, None, content=big.encode()))
    with pytest.raises(ProviderError) as info:
        ics.safe_fetch("https://x.example/big.ics")
    assert info.value.code == "too_large"


# --------------------------------------------------------------------------- ICS parsing + feed generation
@pytest.mark.parametrize("bad", ["not a calendar", "BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nDTSTART:garbage\r\nEND:VEVENT", ""])
def test_invalid_ics_is_a_clean_provider_error(bad):
    with pytest.raises(ProviderError) as info:
        ics.parse_ics(bad, timezone.utc, JUNE)
    assert info.value.code == "invalid_ics"


@pytest.mark.parametrize("broken", [
    "DTSTART:soon", "DTSTART:20300603T100000Z\r\nDTEND:soon", "DTSTART:20300603T100000Z\r\nDTEND:20300603T110000Z\r\nDTEND:20300603T120000Z",
    "DTSTART:20300603T100000Z\r\nDURATION:long", "DTSTART:20300603T100000Z\r\nDURATION:P99999999D", "DTSTART:20300603T100000Z\r\nSEQUENCE:first",
    "DTSTART:20300603T100000Z\r\nRRULE:FREQ=NEVER", "DTSTART:20300603T100000Z\r\nRRULE:FREQ=DAILY\r\nEXDATE:soon",
    "DTSTART:20300603T100000Z\r\nRECURRENCE-ID:soon", "DTSTART:20300603T100000Z\r\nUID:second", "DTSTART:20300603T100000Z\r\nLAST-MODIFIED:soon",
], ids=lambda text: text.replace("DTSTART:20300603T100000Z\r\n", "").replace("\r\n", " + "))
def test_one_event_that_nobody_can_read_does_not_sink_the_others(broken):
    """A school calendar with 200 events must not stay empty because of one."""
    series = vevent("w", "Weekly", "20300604T100000Z", "20300604T110000Z", "RRULE:FREQ=WEEKLY;COUNT=2\r\n")
    parsed, skipped = ics.parse_ics(vcal(vevent("a", "Before", "20300602T100000Z", "20300602T110000Z"),
                                         f"BEGIN:VEVENT\r\nUID:x\r\n{broken}\r\nSUMMARY:Broken\r\nEND:VEVENT\r\n", series), timezone.utc, JUNE)
    assert [(e.title, e.start_time[:10]) for e in parsed] == [("Before", "2030-06-02"), ("Weekly", "2030-06-04"), ("Weekly", "2030-06-11")]
    assert skipped == 1


def test_a_feed_without_ids_that_lists_a_class_twice_has_it_once():
    """An event is recognised by its title and time then, the next time the feed is read, too."""
    lab, essay = (vevent("x", title, f"20300603T{hour}0000Z", f"20300603T{hour}3000Z").replace("UID:x\r\n", "") for title, hour in (("Lab", 10), ("Essay", 12)))
    parsed, skipped = ics.parse_ics(vcal(lab, essay, lab), timezone.utc, JUNE)
    assert ([e.title for e in parsed], skipped) == (["Lab", "Essay"], 1)
    again, _skipped = ics.parse_ics(vcal(essay, lab), timezone.utc, JUNE)
    assert {e.title: e.external_id for e in again} == {e.title: e.external_id for e in parsed} and len({e.external_id for e in parsed}) == 2


def test_times_without_a_zone_are_the_students_own_and_a_day_without_an_end_is_one_day():
    text = vcal(vevent("a", "Practice", "20300603T100000", "20300603T113000"), vevent("b", "Lab", "20300604T100000", "20300604T110000").replace(
        "DTSTART:", "DTSTART;TZID=Our School:"), vevent("c", "Holiday", "20300605", "20300605").replace("DTSTART:", "DTSTART;VALUE=DATE:").replace(
        "DTEND:", "DTEND;VALUE=DATE:"))
    parsed, _skipped = ics.parse_ics(text, ZoneInfo("America/New_York"), JUNE)
    assert {e.title: (e.start_time, e.end_time, e.is_all_day) for e in parsed} == {
        "Practice": ("2030-06-03 14:00:00", "2030-06-03 15:30:00", 0), "Lab": ("2030-06-04 14:00:00", "2030-06-04 15:00:00", 0),
        "Holiday": ("2030-06-05", "2030-06-06", 1)}


def test_one_malformed_vevent_does_not_sink_the_file():
    parsed, skipped = ics.parse_ics(vcal(vevent("ok@x", "Good one", "20300603T100000Z", "20300603T110000Z"),
                                         "BEGIN:VEVENT\r\nSUMMARY:no start\r\nEND:VEVENT\r\n"), timezone.utc, JUNE)
    assert [e.title for e in parsed] == ["Good one"] and skipped >= 1


def every(rule, start="20300601T100000Z"):
    return f"BEGIN:VEVENT\r\nUID:{rule}\r\nDTSTART:{start}\r\nDURATION:PT30M\r\nSUMMARY:x\r\nRRULE:{rule}\r\nEND:VEVENT\r\n"


def zone(rule):
    halves = "".join(f"BEGIN:{half}\r\nDTSTART:19700101T000000\r\nTZOFFSETFROM:+0137\r\nTZOFFSETTO:+0137\r\nRRULE:{rule}\r\n"
                     f"END:{half}\r\n" for half in ("STANDARD", "DAYLIGHT"))
    return f"BEGIN:VTIMEZONE\r\nTZID:Odd Zone\r\n{halves}END:VTIMEZONE\r\n"


ALL_DAY_LONG = "BYHOUR={};BYMINUTE={};BYSECOND={}".format(*(",".join(map(str, range(n))) for n in (24, 60, 60)))


@pytest.mark.parametrize("bomb", [
    every("FREQ=SECONDLY"), every("FREQ=DAILY;BYMONTH=2;BYMONTHDAY=30"), every("FREQ=HOURLY;BYMONTH=2;BYMONTHDAY=30"),
    every("FREQ=HOURLY", start="10000101T000000Z"), every(f"FREQ=DAILY;{ALL_DAY_LONG}"), every(f"FREQ=YEARLY;{ALL_DAY_LONG}"),
    zone("FREQ=SECONDLY") + vevent("z", "x", "", "20300603T110000Z").replace("DTSTART:", "DTSTART;TZID=Odd Zone:20300603T100000"),
], ids=["every-second", "30-feb-daily", "30-feb-hourly", "since-1000", "each-second-of-the-day", "each-second-of-the-year", "time-zone"])
def test_a_tiny_file_cannot_keep_the_server_busy(bomb, monkeypatch):
    """178 bytes used to occupy a worker for minutes: the library follows a rule to the year 9999."""
    monkeypatch.setattr(ics, "READ_SECONDS", 0.2)
    with pytest.raises(ProviderError) as info:
        ics.parse_ics(vcal(bomb), timezone.utc, JUNE)
    assert info.value.code == "too_complex"


def test_a_file_of_a_million_lines_is_refused_before_it_is_parsed(monkeypatch):
    monkeypatch.setattr(ics, "_read_events", lambda *a: pytest.fail("parsed"))
    with pytest.raises(ProviderError) as info:
        ics.parse_ics(vcal("X:1\r\n" * (ics.MAX_LINES + 1)), timezone.utc, JUNE)
    assert info.value.code == "too_large"


def test_reading_stops_at_the_event_limit_and_counts_what_it_left_out(monkeypatch):
    monkeypatch.setattr(ics, "MAX_EVENTS", 5)
    parsed, skipped = ics.parse_ics(vcal(*(every(f"FREQ=DAILY;COUNT={n}") for n in (3, 4, 5, 6))), timezone.utc, JUNE)
    assert len(parsed) == 5 and skipped == 3            # the rest of the second series, and two unopened ones


def test_one_series_that_cannot_be_worked_out_does_not_sink_the_file():
    endless = vevent("e", "From year 1 to 9999", "00010101T000000Z", "99991231T000000Z", "RRULE:FREQ=DAILY\r\n")
    parsed, skipped = ics.parse_ics(vcal(endless, vevent("ok@x", "Good one", "20300603T100000Z", "20300603T110000Z")),
                                    timezone.utc, JUNE)
    assert [e.title for e in parsed] == ["Good one"] and skipped == 1


def test_years_of_past_events_are_left_out_before_parsing_without_changing_the_result(monkeypatch):
    rng, day = random.Random(7), timedelta(days=1)

    def stamp(moment, whole_day):
        return f";VALUE=DATE:{moment:%Y%m%d}" if whole_day else rng.choice((":{:%Y%m%dT%H%M%S}Z", ";TZID=America/New_York:{:%Y%m%dT%H%M%S}")).format(moment)

    def one(number):
        start = JUNE.start + timedelta(hours=rng.randrange(-24 * 400, 24 * 400))
        whole_day, length = rng.random() < 0.3, rng.choice((day / 24, day, 5 * day, 60 * day))
        end = rng.choice((f"DTEND{stamp(start + max(length, day) if whole_day else start + length, whole_day)}\r\n", "DURATION:P3D\r\n", ""))
        extra = rng.choice(("", "", "", "RRULE:FREQ=WEEKLY;COUNT=30\r\n", "RDATE:20300610T100000Z\r\n", "DESCRIPTION:DTSTART:19990101\r\n"))
        return f"BEGIN:VEVENT\r\nUID:{number}\r\nDTSTART{stamp(start, whole_day)}\r\n{end}{extra}SUMMARY:{number}\r\nEND:VEVENT\r\n"

    shorter = 0
    for _ in range(40):
        text = vcal(*(one(n) for n in range(25)))
        kept = ics._drop_far_events(text, JUNE)
        shorter += len(text) - len(kept)
        with monkeypatch.context() as unfiltered:
            unfiltered.setattr(ics, "_drop_far_events", lambda whole, _window: whole)
            everything = ics.parse_ics(text, timezone.utc, JUNE)
        assert ics.parse_ics(text, timezone.utc, JUNE) == everything
    assert shorter > 0
    cut_off = vcal(vevent("old", "x", "20100603T100000Z", "20100603T110000Z")).split("END:VEVENT")[0]
    assert ics._drop_far_events(cut_off, JUNE) == cut_off           # half a file must not turn into a whole one


def test_control_characters_are_stripped_and_long_fields_capped():
    parsed, _ = ics.parse_ics(vcal(vevent("x@x", "Title\x00with\x07controls" + "A" * 400, "20300603T100000Z",
                                          "20300603T110000Z", "DESCRIPTION:" + "B" * 5000 + "\r\n")), timezone.utc, JUNE)
    event = parsed[0]
    assert "\x00" not in event.title and "\x07" not in event.title and len(event.title) <= 255
    assert len(event.description) <= 2000


def test_unicode_and_emoji_survive_a_round_trip_through_the_feed():
    feed = [{"id": 7, "title": "Révision 🧪 chimie", "description": "x, y; z", "location": "Salle 2",
             "start_time": "2030-06-03 10:00:00", "end_time": "2030-06-03 11:00:00", "is_all_day": 0}]
    cal = icalendar.Calendar.from_ical(ics.build_ics(feed, "Syllabix"))
    vev = next(iter(cal.walk("VEVENT")))
    assert str(vev["SUMMARY"]) == "Révision 🧪 chimie" and str(vev["DESCRIPTION"]) == "x, y; z"
    assert str(vev["UID"]).startswith("sp-") and str(vev["UID"]).endswith("@smartplanner")   # frozen legacy suffix


# --------------------------------------------------------------------------- encryption at rest
def test_secrets_round_trip_and_never_appear_in_the_ciphertext():
    token = secret_box.encrypt("ya29.super-secret")
    assert token.startswith("v1:") and "super-secret" not in token
    assert secret_box.decrypt(token) == "ya29.super-secret"
    assert secret_box.encrypt(None) is None and secret_box.decrypt(None) is None


@pytest.mark.parametrize("junk", ["", "plain-text", "v1:not-a-fernet-token", "v2:whatever"])
def test_undecryptable_values_return_none_instead_of_raising(junk):
    assert secret_box.decrypt(junk) is None


def test_key_rotation_keeps_old_ciphertexts_readable(monkeypatch):
    old_key, new_key = Fernet.generate_key().decode(), Fernet.generate_key().decode()
    monkeypatch.setenv("CALENDAR_ENCRYPTION_KEY", old_key)
    stored = secret_box.encrypt("refresh-token")
    monkeypatch.setenv("CALENDAR_ENCRYPTION_KEY", f"{new_key},{old_key}")       # prepend the new key
    assert secret_box.decrypt(stored) == "refresh-token"
    monkeypatch.setenv("CALENDAR_ENCRYPTION_KEY", new_key)                      # old key retired
    assert secret_box.decrypt(stored) is None
    monkeypatch.setenv("CALENDAR_ENCRYPTION_KEY", "not-a-key")
    with pytest.raises(secret_box.KeyNotUsable, match="without quotes: python -c"):
        secret_box.encrypt("x")


def test_digest_is_stable_and_hex():
    assert secret_box.digest("abc") == secret_box.digest("abc") and len(secret_box.digest("abc")) == 64

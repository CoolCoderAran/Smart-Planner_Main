"""Calendar providers without a network or database: free/busy mapping from Google, Outlook and
ICS, the Outlook OAuth URL (PKCE, scopes) and setup hints, renewing the sign-in at Google and
Outlook, the SSRF guard for ICS URLs, ICS parsing of hostile files, feed generation, and
encryption at rest (secret_box)."""
import random
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import icalendar
import pytest
from cryptography.fernet import Fernet

import calendar_engine as eng
import calendar_providers
import secret_box
from calendar_providers import google, ics, microsoft
from calendar_providers.base import Connection, ProviderError, Window, http
from support.calendar_fakes import vcal, vevent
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
def test_outlook_needs_both_client_variables_and_says_which(monkeypatch):
    monkeypatch.delenv("MS_CLIENT_ID", raising=False)
    monkeypatch.delenv("MS_CLIENT_SECRET", raising=False)
    hint = {p["id"]: p for p in eng.provider_availability()}["microsoft"]
    assert hint["configured"] is False and "MS_CLIENT_ID" in hint["setup_hint"] and "MS_CLIENT_SECRET" in hint["setup_hint"]
    monkeypatch.setenv("MS_CLIENT_ID", "msid")
    monkeypatch.setenv("MS_CLIENT_SECRET", "mssecret")
    assert {p["id"]: p for p in eng.provider_availability()}["microsoft"]["configured"] is True


def test_outlook_auth_url_uses_pkce_state_and_the_needed_scopes(monkeypatch):
    monkeypatch.setenv("MS_CLIENT_ID", "msid")
    monkeypatch.setenv("MS_CLIENT_SECRET", "mssecret")
    verifier, challenge = microsoft.pkce_pair()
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
            Connection(1, 1, o.name, "primary", access_token="old", refresh_token=refresh_token, token_expiry=expiry,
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
    assert ics.validate_public_url("webcal://university.example/feed.ics").startswith("https://university.example")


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
    with pytest.raises(RuntimeError):
        secret_box.encrypt("x")


def test_digest_is_stable_and_hex():
    assert secret_box.digest("abc") == secret_box.digest("abc") and len(secret_box.digest("abc")) == 64

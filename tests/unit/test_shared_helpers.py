"""The small helpers every module shares: clock labels, stored times, switches, e-mail addresses, PKCE and the
answer to too many requests."""
import base64
import hashlib
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from flask import Flask

import api
import auth
import scheduling_data
import settings_store
import throttle
import timezones
import validator

NY = ZoneInfo("America/New_York")


@pytest.mark.parametrize("minutes, us, iso", [(0, "12:00 AM", "00:00"), (5, "12:05 AM", "00:05"), (12 * 60, "12:00 PM", "12:00"),
                                              (17 * 60 + 30, "5:30 PM", "17:30"), (24 * 60, "12:00 AM", "00:00")])
def test_a_time_of_day_reads_the_way_the_student_likes_it(minutes, us, iso):
    assert timezones.clock_at(minutes) == us and timezones.clock_at(minutes, use_24h=True) == iso


def test_hours_on_an_axis_have_no_minutes():
    assert [timezones.hour_label(h) for h in (0, 9, 12, 23, 24)] == ["12 AM", "9 AM", "12 PM", "11 PM", "12 AM"]
    assert [timezones.hour_label(h, use_24h=True) for h in (0, 9, 24)] == ["00:00", "09:00", "00:00"]
    assert timezones.minutes_of_day("09:05") == 545


def test_a_stored_time_goes_out_as_utc():
    for value in ("2027-03-14 06:30:00", datetime(2027, 3, 14, 6, 30), datetime(2027, 3, 14, 2, 30, tzinfo=timezone(-timedelta(hours=4)))):
        assert timezones.utc_iso(value) == "2027-03-14T06:30:00Z"
    assert timezones.utc_iso(None) is None and timezones.utc_iso("soon") is None


def test_the_span_of_a_stored_event():
    def span(start, end, whole_days=0):
        return scheduling_data.event_span({"start_time": start, "end_time": end, "is_all_day": whole_days}, NY)
    start, end = span("2027-03-14 06:30:00", "2027-03-14 07:30:00")
    assert (end - start).total_seconds() == 3600 and start == datetime(2027, 3, 14, 6, 30, tzinfo=timezone.utc)
    start, end = span("2027-03-14", "2027-03-15", 1)                    # the clocks change: this day has 23 hours
    assert start == datetime(2027, 3, 14, tzinfo=NY) and (end.astimezone(timezone.utc) - start.astimezone(timezone.utc)).total_seconds() == 23 * 3600
    for unreadable in ("", "tomorrow", "2027-02-30"):
        assert span(unreadable, "2027-03-15") is None and span("2027-03-14", unreadable, 1) is None


def test_what_counts_as_switched_on():
    assert all(api.truthy(v) for v in (True, 1, "1", "true", "On", " yes "))
    assert not any(api.truthy(v) for v in (False, 0, None, "", "0", "off", "2", []))


@pytest.mark.parametrize("address, fine", [("ada@example.com", True), ("ada.l+math@mail.example.co.uk", True), ("ada@example", False),
                                           ("ada lovelace@example.com", False), ("ada@example..com", False), ("a" * 250 + "@a.de", False),
                                           ("ada@-example.com", False), ("ädä@example.com", False)])
def test_settings_and_sign_up_accept_the_same_addresses(address, fine):
    """They used to differ, so an address could be saved in Settings that "Forgot password?" then refused."""
    assert validator.email_is_plausible(address) is fine
    assert (settings_store._coerce("email", address)[1] is None) is fine


def test_a_pkce_challenge_is_the_hash_of_its_secret():
    verifier, challenge = auth.pkce_pair()
    assert base64.urlsafe_b64decode(challenge + "=") == hashlib.sha256(verifier.encode()).digest() and 43 <= len(verifier) <= 128
    assert auth.pkce_pair()[0] != verifier


def test_a_refusal_says_when_to_come_back():
    with Flask("test").app_context():
        answer, status, headers = throttle.refusal(90)
        assert status == 429 and headers == {"Retry-After": "90"}
        assert answer.get_json() == {"error": "Too many attempts. Please try again in 2 minutes.", "code": "RATE_LIMITED", "retry_after": 90}

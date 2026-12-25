"""The gate every AI-proposed schedule passes before it can touch the calendar (validator.py), and the
auth throttle's pure helpers: which client IP is trusted behind proxies, and the retry message."""
import pytest
from flask import Flask

import throttle
from validator import MAX_SCHEDULE_BLOCKS, MAX_TITLE_LENGTH, validate_schedule


def block(date="2030-03-04", start="09:00", end="10:00", **kw):
    return {"title": "Calc review", "date": date, "start_time": start, "end_time": end, **kw}


@pytest.mark.parametrize("proposed", [None, [], ""])
def test_no_schedule_is_valid_and_changes_nothing(proposed):
    assert validate_schedule(proposed) == (True, None, None)


def test_a_valid_schedule_is_sanitised():
    ok, clean, err = validate_schedule([block(task_id=7, title="  Calc review  ", extra="dropped"), block(start="10:00", end="11:30")])
    assert ok and err is None
    assert clean[0] == {"task_id": 7, "title": "Calc review", "date": "2030-03-04", "start_time": "09:00", "end_time": "10:00",
                        "duration_minutes": 60}
    assert clean[1]["duration_minutes"] == 90 and clean[1]["task_id"] is None       # back-to-back is not a collision
    assert "extra" not in clean[0]


def test_titles_are_capped_and_defaulted():
    ok, clean, _ = validate_schedule([block(title="x" * 1000), {"date": "2030-03-04", "start_time": "12:00", "end_time": "12:30"}])
    assert ok and len(clean[0]["title"]) == MAX_TITLE_LENGTH and clean[1]["title"] == "Study Block"


@pytest.mark.parametrize("proposed, message", [
    ({"date": "2030-03-04"}, "Invalid schedule format: Expected a list of time blocks."),
    ("09:00-10:00", "Invalid schedule format: Expected a list of time blocks."),
    ([block(start=f"{h:02d}:00", end=f"{h:02d}:30", date=f"2030-03-{d:02d}") for d in range(1, 4) for h in range(6, 24)],
     "Schedule contains too many proposed blocks."),
    ([block(), "not a block"], "Block #2 has an invalid format."),
    ([block(date="2030-02-30")], "Block #1 has malformed date/time formats."),        # no Feb 30
    ([block(date="04/03/2030")], "Block #1 has malformed date/time formats."),
    ([block(date="9999-12-31")], "Block #1 has malformed date/time formats."),        # overflows in another time zone
    ([block(start="9am")], "Block #1 has malformed date/time formats."),
    ([block(start="24:00")], "Block #1 has malformed date/time formats."),
    ([block(end="")], "Block #1 has malformed date/time formats."),
    ([block(start="10:00", end="10:00")], "Block #1 ends before or at its start time."),
    ([block(start="23:00", end="01:00")], "Block #1 ends before or at its start time."),   # no implicit overnight
    ([block(), block(start="09:59", end="11:00")], "Schedule collision detected between overlapping time blocks."),
    ([block(start="08:00", end="12:00"), block()], "Schedule collision detected between overlapping time blocks."),
])
def test_unsafe_schedules_are_refused_with_the_reason(proposed, message):
    assert validate_schedule(proposed) == (False, None, message)


def test_exactly_the_maximum_number_of_blocks_is_allowed():
    blocks = [block(date=f"2030-03-{1 + i // 10:02d}", start=f"{8 + i % 10:02d}:00", end=f"{8 + i % 10:02d}:45")
              for i in range(MAX_SCHEDULE_BLOCKS)]
    ok, clean, _ = validate_schedule(blocks)
    assert ok and len(clean) == MAX_SCHEDULE_BLOCKS


def test_a_leap_day_block_is_valid():
    assert validate_schedule([block(date="2028-02-29")])[0] is True


# --------------------------------------------------------------------------- throttle helpers
@pytest.mark.parametrize("trusted, forwarded, remote, expected", [
    ("1", "203.0.113.9", "10.0.0.2", "203.0.113.9"),                       # one proxy (Render): it appends the real client
    ("1", "6.6.6.6, 203.0.113.9", "10.0.0.2", "203.0.113.9"),              # a spoofed left-most entry is ignored
    ("2", "6.6.6.6, 203.0.113.9, 10.1.1.1", "10.0.0.2", "203.0.113.9"),    # CDN + load balancer
    ("2", "203.0.113.9", "10.0.0.2", "10.0.0.2"),                          # fewer hops than trusted: fall back to the socket
    ("0", "6.6.6.6", "198.51.100.7", "198.51.100.7"),                      # no proxy: headers are never trusted
    ("lots", "203.0.113.9", "10.0.0.2", "203.0.113.9"),                    # unparseable setting: the safe default of 1
    ("1", " , ,", "10.0.0.2", "10.0.0.2"),
    ("1", "", None, "unknown"),
])
def test_the_client_ip_comes_from_the_trusted_proxy_hop_only(monkeypatch, trusted, forwarded, remote, expected):
    monkeypatch.setenv("TRUSTED_PROXY_COUNT", trusted)
    environ = {"REMOTE_ADDR": remote} if remote else {}
    with Flask(__name__).test_request_context(headers={"X-Forwarded-For": forwarded}, environ_base=environ):
        assert throttle.client_ip() == expected


@pytest.mark.parametrize("ip, place", [
    ("203.0.113.9", "203.0.113.9"), ("::ffff:203.0.113.9", "203.0.113.9"),
    ("2001:db8:1:2:3:4:5:6", "2001:db8:1:2::/64"), ("2001:db8:1:2:ffff::1", "2001:db8:1:2::/64"), ("2001:db8:1:3::1", "2001:db8:1:3::/64"),
    ("fe80::1%eth0", "fe80::/64"), ("::1", "::/64"), ("not an address", "not an address"), ("203.0.113.9:5123", "203.0.113.9:5123"),
])
def test_an_ipv6_connection_is_one_place_whichever_of_its_addresses_it_uses(ip, place):
    with Flask(__name__).test_request_context(headers={"X-Forwarded-For": ip}):
        assert throttle.visitor() == place


@pytest.mark.parametrize("seconds, text", [
    (1, "1 seconds"), (59, "59 seconds"), (60, "1 minute"), (61, "2 minutes"), (3599, "60 minutes"),
    (3600, "1 hour"), (3601, "2 hours"), (7200, "2 hours"), (86400, "24 hours"),
])
def test_the_retry_message_rounds_up_to_a_friendly_unit(seconds, text):
    assert throttle.retry_message(seconds) == f"Too many attempts. Please try again in {text}."

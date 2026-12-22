"""What arrives from outside, before any view sees it: JSON bodies (safe_json), time zones and dates (timezones)."""
from zoneinfo import ZoneInfo

import pytest

import safe_json
import timezones


@pytest.mark.parametrize("body", [
    "", "null", "5", '"text"', "[1]", "[{}]", '{"a": 1', '{"a": NaN}', '{"a": -Infinity}', '{"a": [1e999]}',
    '{"a": ' + "[" * 100_000, '{"a": ' + "[" * 40 + "]" * 40 + "}", '{"a":' * 40 + "1" + "}" * 40,
])
def test_a_body_is_an_object_of_ordinary_values_or_malformed(body):
    with pytest.raises(ValueError):
        safe_json.loads(body)


def test_characters_postgresql_cannot_store_are_left_out():
    body = br'{"a\u0000": ["x\u0000y", {"b": "\ud83d"}], "smile": "\ud83d\ude00", "n": 1.5, "big": 12345678901234567890, "no": null}'
    assert safe_json.loads(body) == {"a": ["xy", {"b": ""}], "smile": "\U0001F600", "n": 1.5, "big": 12345678901234567890, "no": None}
    assert safe_json.loads('{"a": ' + "[" * 30 + "]" * 30 + "}")                            # deep, but not absurd


@pytest.mark.parametrize("name", ["", "Mars/Olympus", "../../etc/passwd", "/etc/passwd", "Europe", "x" * 5000, "a\0b", "\ud800", None, 5, ["UTC"]])
def test_no_name_breaks_the_time_zone_lookup(name):
    assert timezones.zone(name) is None and timezones.zone(name, "fallback") == "fallback"


def test_a_real_time_zone_is_found():
    assert timezones.zone("America/New_York", "fallback") == ZoneInfo("America/New_York")


@pytest.mark.parametrize("text", ["", "tomorrow", "2027-02-29", "2027-1", "0001-01-01", "1899-12-31", "2200-01-01", "9999-12-31", None, 20270101])
def test_a_day_is_a_real_date_in_a_plausible_year(text):
    with pytest.raises(ValueError):
        timezones.parse_day(text)


def test_the_first_and_last_plausible_days():
    assert [timezones.parse_day(d).isoformat() for d in ("1900-01-01", "2028-02-29", "2199-12-31")] == ["1900-01-01", "2028-02-29", "2199-12-31"]

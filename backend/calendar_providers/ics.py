"""Universal .ics support: safe parsing, generation, SSRF-guarded fetching.

* parse_ics()    untrusted text -> RemoteEvent list (RRULEs expanded, floating times placed in
                 the student's timezone, de-dup keys derived from UID).
* build_ics()    local events -> a standards-correct VCALENDAR (escaping and 75-octet folding are
                 done by the icalendar library, not by hand).
* safe_fetch()   downloads a calendar URL without letting a student point our server at
                 localhost, a cloud-metadata address or any private network.
"""
from __future__ import annotations

import hashlib
import json
import re
import socket
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urljoin, urlsplit

import icalendar
import recurring_ical_events

import config
import cpu_limit
from timezones import parse_utc, utc_text

from .base import (Connection, Provider, ProviderError, PullResult, RemoteEvent, Window, all_day_bounds, http,
                   naive_utc)
from .public_http import PublicAdapter, is_public

MAX_ICS_BYTES = 5 * 1024 * 1024
MAX_EVENTS = 5000
MAX_LINES = 200_000             # 5 MB of ordinary events have 150,000
READ_SECONDS = 3                # processor time for a small file, and as much again for each MB
MAX_REDIRECTS = 3
FETCH_TIMEOUT = 12              # seconds without an answer
FETCH_DEADLINE = 25             # seconds for a whole download
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_DAYS = re.compile(r"^DT(?:START|END)[^:\r\n]*:(\d{8})", re.M)
_MORE_DATES = re.compile(r"^(?:RRULE|RDATE|RECURRENCE-ID|DURATION)", re.M)
_NAME = re.compile(r"^X-WR-CALNAME(?:;[^:\r\n]*)?:([^\r\n]*(?:\r?\n[ \t][^\r\n]*)*)", re.M | re.I)


# ---------------------------------------------------------------------------
# SSRF-guarded fetch
# ---------------------------------------------------------------------------

def validate_public_url(url: str) -> str:
    """Return a normalised https/http URL or raise ProviderError. Blocks non-web schemes,
    embedded credentials, odd ports and any host that resolves to a non-public address."""
    url = (url or "").strip()
    if url.lower().startswith("webcal://"):
        url = "https://" + url[9:]
    elif url.lower().startswith("webcals://"):
        url = "https://" + url[10:]
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError:                      # "http://[::1" or port 99999
        raise ProviderError("That link isn't a valid web address.", "bad_url") from None
    if parts.scheme not in ("http", "https") or not host:
        raise ProviderError("Enter a link that starts with https:// or webcal://.", "bad_url")
    if parts.username or parts.password:
        raise ProviderError("Calendar links with a username or password aren't supported.", "bad_url")
    if port not in (None, 80, 443):
        raise ProviderError("That link uses an unsupported port.", "bad_url")
    if config.private_hosts_allowed():
        return url
    try:                                    # an IP literal is judged on its own value, never via DNS
        public = is_public(host)
    except ValueError:
        try:
            found = socket.getaddrinfo(host, port or 443, type=socket.SOCK_STREAM)
        except (socket.gaierror, UnicodeError):
            raise ProviderError("We couldn't find that calendar address.", "bad_url") from None
        public = all(is_public(entry[4][0]) for entry in found)
    if not public:
        raise ProviderError("That address isn't a public calendar link.", "bad_url")
    return url


def safe_fetch(url: str) -> str:
    """GET a calendar URL (redirects re-validated; size and time are capped). Returns decoded text."""
    url = validate_public_url(url)
    with PublicAdapter(FETCH_DEADLINE) as adapter:
        try:
            return _fetch(url, adapter)
        except ProviderError:
            raise
        except Exception:  # noqa: BLE001 - requests exceptions; never echo the URL (may hold a secret token)
            raise ProviderError("We couldn't reach that calendar link.", "network", retryable=True) from None


def _fetch(current, adapter):
    for _ in range(MAX_REDIRECTS + 1):
        response = http.request("GET", current, adapter=adapter, timeout=FETCH_TIMEOUT, allow_redirects=False,
                                stream=True, headers={"Accept": "text/calendar, text/plain;q=0.8, */*;q=0.5",
                                                      "User-Agent": "Syllabix-Calendar/1.0"})
        if response.status_code in (301, 302, 303, 307, 308):
            current = validate_public_url(urljoin(current, response.headers.get("Location", "")))
            continue
        if response.status_code in (401, 403):
            raise ProviderError("That calendar link needs a login or has expired.", "auth")
        if response.status_code == 404:
            raise ProviderError("That calendar link wasn't found. Check it and try again.", "not_found")
        if response.status_code != 200:
            raise ProviderError(f"The calendar server answered with an error ({response.status_code}).",
                                "http", retryable=response.status_code >= 500, status=response.status_code)
        chunks, total = [], 0
        for chunk in response.iter_content(chunk_size=64 * 1024):
            total += len(chunk)
            if total > MAX_ICS_BYTES:
                raise ProviderError("That calendar file is too large (5 MB limit).", "too_large")
            chunks.append(chunk)
        if adapter.late:                    # what we have may be half a calendar
            raise ProviderError("That calendar link takes too long to answer.", "network", retryable=True)
        return b"".join(chunks).decode("utf-8-sig", errors="replace")
    raise ProviderError("That calendar link redirects too many times.", "bad_url")


# ---------------------------------------------------------------------------
# parsing
# ---------------------------------------------------------------------------

def _clean(value, limit) -> str:
    return _CONTROL.sub("", str(value or "")).strip()[:limit]


def calendar_name(text) -> str:
    """What the calendar in this .ics text is called, or an empty string."""
    found = _NAME.search(text.split("BEGIN:VEVENT", 1)[0])
    name = re.sub(r"\r?\n[ \t]", "", found[1]) if found else ""
    return " ".join(_clean(re.sub(r"\\([\\;,nN])", lambda c: " " if c[1] in "nN" else c[1], name), 200).split())


def _to_utc(value, user_tz):
    """date -> (str, all_day=True); datetime -> UTC 'YYYY-MM-DD HH:MM:SS' (floating = student's tz)."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=user_tz)
        return utc_text(value), False
    return value.strftime("%Y-%m-%d"), True


def _drop_far_events(text, window):
    """An export holds years of events, and the parser takes as long for each one as for those we
    want. Leaves out the single ones whose dates certainly lie outside the window."""
    first = (window.start - timedelta(days=1)).strftime("%Y%m%d")
    last = (window.end + timedelta(days=1)).strftime("%Y%m%d")
    head, *events = re.split(r"^(?=BEGIN:VEVENT)", text, flags=re.M)
    kept = [head]
    for block in events:
        event, end, rest = block.partition("END:VEVENT")
        days = _DAYS.findall(event)
        far = end and len(days) == 2 and (max(days) < first or min(days) > last) and not _MORE_DATES.search(event)
        kept.append(rest.lstrip() if far else block)
    return "".join(kept)


def _occurrences(series, window):
    """The events inside the window, one at a time so that the caller can stop at its limit.
    None stands for a series that can't be worked out."""
    for one in series:
        try:
            for occurrence in one.between(window.start, window.end):
                yield occurrence.as_component(False)
        except Exception:  # noqa: BLE001 - e.g. dates at the end of the calendar; the others are fine
            yield None


def parse_ics(text: str, user_tz=timezone.utc, window: Window = None, unreadable: set = None):
    """Parse untrusted .ics text. Returns (events, skipped). Raises ProviderError if unparseable.
    ``unreadable``: a set that gets the UIDs of events that are in the text but can't be read.

    De-dup key (RemoteEvent.external_id): the UID, or UID#<start> for instances of a recurring
    series so each occurrence is its own row. The same UID in a later upload updates in place."""
    if not text or "BEGIN:VCALENDAR" not in text.upper():
        raise ProviderError("That doesn't look like an .ics calendar file.", "invalid_ics")
    window = window or Window.default()
    text = _drop_far_events(text, window)
    if text.count("\n") > MAX_LINES:
        raise ProviderError("That calendar file has too many entries.", "too_large")
    try:
        return cpu_limit.run(READ_SECONDS * (1 + len(text) / 1_000_000), _read_events, text, user_tz, window,
                             set() if unreadable is None else unreadable)
    except cpu_limit.TooSlow:
        raise ProviderError("That calendar is too complicated for us to read.", "too_complex") from None


def _readable(event):
    alone = icalendar.Calendar()
    alone.add_component(event)
    try:
        return bool(recurring_ical_events.of(alone).series)
    except Exception:  # noqa: BLE001 - it raises whatever the broken part leads to
        return False


def _series(calendar):
    """``(the events, one entry for each series; the broken ones)``. Real-world feeds contain events without a start,
    with two ends or an unreadable rule, and ONE of them makes the library reject the whole calendar."""
    broken = []

    def keep(usable):
        parts, calendar.subcomponents = calendar.subcomponents, []
        for part in parts:
            (calendar.subcomponents if part.name != "VEVENT" or usable(part) else broken).append(part)
    keep(lambda event: event.get("DTSTART") is not None)
    try:
        series = recurring_ical_events.of(calendar).series
    except Exception:  # noqa: BLE001
        keep(_readable)
        series = recurring_ical_events.of(calendar).series
    return iter(series), broken


def _uid(event):
    return _clean(event.get("UID"), 255)


def _read_events(text, user_tz, window, unreadable):
    try:
        calendar = icalendar.Calendar.from_ical(text)
        series, broken = _series(calendar)
    except Exception:  # noqa: BLE001 - the parser raises assorted exception types on bad input
        raise ProviderError("We couldn't read that calendar file.", "invalid_ics") from None
    unreadable.update(map(_uid, broken))
    recurring_uids = {
        str(c.get("UID")) for c in calendar.walk("VEVENT")
        if c.get("RRULE") or c.get("RDATE") or c.get("RECURRENCE-ID")
    }

    events, skipped, seen = [], len(broken), set()
    for comp in _occurrences(series, window):
        if len(events) >= MAX_EVENTS:
            skipped += 1 + sum(1 for _unopened in series)
            break
        if comp is None:
            skipped += 1
            continue
        try:
            start_value = comp["DTSTART"].dt
            end_prop = comp.get("DTEND")
            end_value = end_prop.dt if end_prop is not None else comp.end
            start_text, all_day = _to_utc(start_value, user_tz)
            end_text, _ = _to_utc(end_value, user_tz)
            if all_day and end_text <= start_text:
                end_text = (start_value + timedelta(days=1)).strftime("%Y-%m-%d")
            summary = _clean(comp.get("SUMMARY"), 255) or "(No title)"
            description = _clean(comp.get("DESCRIPTION"), 2000)
            location = _clean(comp.get("LOCATION"), 255)
            status = str(comp.get("STATUS") or "").upper()
            # RFC 5545 TRANSP (default OPAQUE); Outlook exports use X-MICROSOFT-CDO-BUSYSTATUS.
            transp = str(comp.get("TRANSP") or "").upper()
            busy_status = str(comp.get("X-MICROSOFT-CDO-BUSYSTATUS") or "").upper()
            transparency = ("transparent" if transp == "TRANSPARENT" or (not transp and busy_status == "FREE")
                            else "opaque")
            uid = _uid(comp) or hashlib.sha1(f"{summary}|{start_text}".encode()).hexdigest()
            key = f"{uid}#{start_text}" if uid in recurring_uids else uid
            if key in seen:                 # duplicate inside the same file
                skipped += 1
                continue
            seen.add(key)
            modified = comp.get("LAST-MODIFIED") or comp.get("DTSTAMP")
            modified_at = None
            if modified is not None and isinstance(modified.dt, datetime):
                modified_at = naive_utc(parse_utc(modified.dt))
            fingerprint = hashlib.sha1(json.dumps(
                [summary, description, location, start_text, end_text, all_day, status, str(comp.get("SEQUENCE") or ""),
                 transparency]
            ).encode()).hexdigest()
            events.append(RemoteEvent(
                external_id=key[:500], title=summary, description=description, location=location,
                start_time=start_text, end_time=end_text, is_all_day=1 if all_day else 0,
                etag=fingerprint, modified_at=modified_at, deleted=(status == "CANCELLED"),
                category="Calendar", transparency=transparency,
            ))
        except Exception:  # noqa: BLE001 - one malformed VEVENT must not sink the whole import
            skipped += 1
            unreadable.add(_uid(comp))
    return events, skipped


# ---------------------------------------------------------------------------
# generation
# ---------------------------------------------------------------------------


def build_ics(events, calendar_name="Syllabix") -> bytes:
    """Local events -> VCALENDAR bytes. UIDs are stable (sp-<id>@smartplanner) so subscribers
    update instead of duplicating. (Deadlines bring their own ``uid``: task_export.deadline_events.)"""
    cal = icalendar.Calendar()
    cal.add("PRODID", "-//Syllabix//Calendar//EN")
    cal.add("VERSION", "2.0")
    cal.add("CALSCALE", "GREGORIAN")
    cal.add("METHOD", "PUBLISH")
    cal.add("X-WR-CALNAME", calendar_name)
    cal.add("X-PUBLISHED-TTL", "PT1H")
    cal.add("REFRESH-INTERVAL", icalendar.vDuration(timedelta(hours=1)), parameters={"VALUE": "DURATION"})
    now = datetime.now(timezone.utc)
    for row in events:
        vevent = icalendar.Event()
        # UID suffix kept from before the Syllabix rename so subscribed calendars do not duplicate events.
        vevent.add("UID", row.get("uid") or f"sp-{row['id']}@smartplanner")
        vevent.add("DTSTAMP", now)
        vevent.add("SUMMARY", _CONTROL.sub("", row["title"]))           # (a control character makes the whole file invalid)
        if row.get("transparent"):
            vevent.add("TRANSP", "TRANSPARENT")
        if row["is_all_day"]:
            start, end = all_day_bounds(row)
            vevent.add("DTSTART", date.fromisoformat(start))
            vevent.add("DTEND", date.fromisoformat(end))
        else:
            vevent.add("DTSTART", parse_utc(row["start_time"]))
            vevent.add("DTEND", parse_utc(row["end_time"]))
        if row.get("description"):
            vevent.add("DESCRIPTION", _CONTROL.sub("", row["description"]))
        if row.get("location"):
            vevent.add("LOCATION", _CONTROL.sub("", row["location"]))
        if row.get("category"):
            vevent.add("CATEGORIES", [_CONTROL.sub("", row["category"])])
        updated = row.get("updated_at")
        if isinstance(updated, datetime):
            stamp = parse_utc(updated)
            vevent.add("LAST-MODIFIED", stamp)
            vevent.add("SEQUENCE", int(stamp.timestamp()) % (2 ** 31))
        cal.add_component(vevent)
    if not cal.subcomponents:                   # a calendar has to contain something (RFC 5545, 3.6): the time zone we use
        utc, standard = icalendar.Timezone(), icalendar.TimezoneStandard()
        utc.add("TZID", "Etc/UTC")
        standard.add("DTSTART", datetime(1970, 1, 1))
        standard.add("TZOFFSETFROM", timedelta(0))
        standard.add("TZOFFSETTO", timedelta(0))
        utc.add_component(standard)
        cal.add_component(utc)
    return cal.to_ical()


# ---------------------------------------------------------------------------
# provider (subscribed .ics URL: read-only, pulled on sync)
# ---------------------------------------------------------------------------

class IcsProvider(Provider):
    def pull(self, conn: Connection, window: Window) -> PullResult:
        if not conn.source_url:
            raise ProviderError("This calendar has no link to refresh from.", "no_source")
        unreadable = set()
        events, _skipped = parse_ics(safe_fetch(conn.source_url), conn.user_tz, window, unreadable)
        return PullResult(events=events, next_sync_token=None, full=True, unreadable=unreadable)

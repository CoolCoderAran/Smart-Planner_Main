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
import ipaddress
import json
import os
import re
import socket
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urljoin, urlsplit

import icalendar
import recurring_ical_events

from .base import (Connection, Provider, ProviderError, PullResult, RemoteEvent, Window, http,
                   naive_utc, utc_str)

MAX_ICS_BYTES = 5 * 1024 * 1024
MAX_EVENTS = 5000
MAX_REDIRECTS = 3
FETCH_TIMEOUT = 12
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


# ---------------------------------------------------------------------------
# SSRF-guarded fetch
# ---------------------------------------------------------------------------

def _private_ip(ip) -> bool:
    return (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast
            or ip.is_reserved or ip.is_unspecified)


def validate_public_url(url: str) -> str:
    """Return a normalised https/http URL or raise ProviderError. Blocks non-web schemes,
    embedded credentials, odd ports and any host that resolves to a non-public address."""
    url = (url or "").strip()
    if url.lower().startswith("webcal://"):
        url = "https://" + url[9:]
    elif url.lower().startswith("webcals://"):
        url = "https://" + url[10:]
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ProviderError("Enter a link that starts with https:// or webcal://.", "bad_url")
    if parts.username or parts.password:
        raise ProviderError("Calendar links with a username or password aren't supported.", "bad_url")
    if parts.port not in (None, 80, 443):
        raise ProviderError("That link uses an unsupported port.", "bad_url")
    # Test-only escape hatch (never set in production): lets the suite use a local server.
    if os.environ.get("ICS_ALLOW_PRIVATE_HOSTS") == "1":
        return url
    try:                                    # an IP literal is judged on its own value, never via DNS
        literal = ipaddress.ip_address(parts.hostname.strip("[]"))
    except ValueError:
        literal = None
    if literal is not None:
        if _private_ip(literal):
            raise ProviderError("That address isn't a public calendar link.", "bad_url")
        return url
    try:
        resolved = {ai[4][0] for ai in socket.getaddrinfo(parts.hostname, parts.port or 443, type=socket.SOCK_STREAM)}
    except socket.gaierror:
        raise ProviderError("We couldn't find that calendar address.", "bad_url") from None
    for address in resolved:
        try:
            if _private_ip(ipaddress.ip_address(address.split("%")[0])):
                raise ProviderError("That address isn't a public calendar link.", "bad_url")
        except ValueError:
            raise ProviderError("That address isn't a public calendar link.", "bad_url") from None
    return url


def safe_fetch(url: str, max_bytes: int = MAX_ICS_BYTES) -> str:
    """GET a calendar URL (redirects re-validated, size-capped). Returns decoded text."""
    current = validate_public_url(url)
    for _ in range(MAX_REDIRECTS + 1):
        try:
            response = http.request("GET", current, timeout=FETCH_TIMEOUT, allow_redirects=False, stream=True,
                                    headers={"Accept": "text/calendar, text/plain;q=0.8, */*;q=0.5",
                                             "User-Agent": "Syllabix-Calendar/1.0"})
        except Exception:  # noqa: BLE001 - requests exceptions; never echo the URL (may hold a secret token)
            raise ProviderError("We couldn't reach that calendar link.", "network", retryable=True) from None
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
            if total > max_bytes:
                raise ProviderError("That calendar file is too large (5 MB limit).", "too_large")
            chunks.append(chunk)
        return b"".join(chunks).decode("utf-8-sig", errors="replace")
    raise ProviderError("That calendar link redirects too many times.", "bad_url")


# ---------------------------------------------------------------------------
# parsing
# ---------------------------------------------------------------------------

def _clean(value, limit) -> str:
    return _CONTROL.sub("", str(value or "")).strip()[:limit]


def _to_utc(value, user_tz):
    """date -> (str, all_day=True); datetime -> UTC 'YYYY-MM-DD HH:MM:SS' (floating = student's tz)."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=user_tz)
        return utc_str(value), False
    return value.strftime("%Y-%m-%d"), True


def parse_ics(text: str, user_tz=timezone.utc, window: Window = None):
    """Parse untrusted .ics text. Returns (events, skipped). Raises ProviderError if unparseable.

    De-dup key (RemoteEvent.external_id): the UID, or UID#<start> for instances of a recurring
    series so each occurrence is its own row. The same UID in a later upload updates in place."""
    if not text or "BEGIN:VCALENDAR" not in text.upper():
        raise ProviderError("That doesn't look like an .ics calendar file.", "invalid_ics")
    try:
        calendar = icalendar.Calendar.from_ical(text)
    except Exception:  # noqa: BLE001 - the parser raises assorted exception types on bad input
        raise ProviderError("We couldn't read that calendar file.", "invalid_ics") from None

    window = window or Window.default()
    # Real-world feeds contain VEVENTs with no DTSTART, and ONE of them makes the recurrence
    # expander reject the whole calendar. Drop those and keep importing everything else.
    usable = [c for c in calendar.subcomponents if not (c.name == "VEVENT" and c.get("DTSTART") is None)]
    dropped = len(calendar.subcomponents) - len(usable)
    calendar.subcomponents = usable
    recurring_uids = {
        str(c.get("UID")) for c in calendar.walk("VEVENT")
        if c.get("RRULE") or c.get("RDATE") or c.get("RECURRENCE-ID")
    }
    try:
        components = recurring_ical_events.of(calendar).between(window.start, window.end)
    except Exception:  # noqa: BLE001
        raise ProviderError("We couldn't read the recurring events in that file.", "invalid_ics") from None

    events, skipped, seen = [], dropped, set()
    for comp in components:
        if len(events) >= MAX_EVENTS:
            skipped += 1
            continue
        try:
            start_prop = comp.get("DTSTART")
            if start_prop is None:
                skipped += 1
                continue
            start_value = start_prop.dt
            end_prop = comp.get("DTEND")
            end_value = end_prop.dt if end_prop is not None else comp.end
            if isinstance(start_value, datetime) != isinstance(end_value, datetime):
                end_value = start_value + (timedelta(days=1) if not isinstance(start_value, datetime) else timedelta(hours=1))
            start_text, all_day = _to_utc(start_value, user_tz)
            end_text, _ = _to_utc(end_value, user_tz)
            if all_day and end_text <= start_text:
                end_text = (start_value + timedelta(days=1)).strftime("%Y-%m-%d")
            if not all_day and end_text < start_text:
                end_text = start_text
            summary = _clean(comp.get("SUMMARY"), 255) or "(No title)"
            description = _clean(comp.get("DESCRIPTION"), 2000)
            location = _clean(comp.get("LOCATION"), 255)
            status = str(comp.get("STATUS") or "").upper()
            # RFC 5545 TRANSP (default OPAQUE); Outlook exports use X-MICROSOFT-CDO-BUSYSTATUS.
            transp = str(comp.get("TRANSP") or "").upper()
            busy_status = str(comp.get("X-MICROSOFT-CDO-BUSYSTATUS") or "").upper()
            transparency = ("transparent" if transp == "TRANSPARENT" or (not transp and busy_status == "FREE")
                            else "opaque")
            uid = _clean(comp.get("UID"), 255) or hashlib.sha1(f"{summary}|{start_text}".encode()).hexdigest()
            key = f"{uid}#{start_text}" if uid in recurring_uids else uid
            if key in seen:                 # duplicate inside the same file
                skipped += 1
                continue
            seen.add(key)
            modified = comp.get("LAST-MODIFIED") or comp.get("DTSTAMP")
            modified_at = None
            if modified is not None and isinstance(modified.dt, datetime):
                stamp = modified.dt if modified.dt.tzinfo else modified.dt.replace(tzinfo=timezone.utc)
                modified_at = naive_utc(stamp)
            fingerprint = hashlib.sha1(json.dumps(
                [summary, description, location, start_text, end_text, all_day, status, str(comp.get("SEQUENCE") or ""),
                 transparency]
            ).encode()).hexdigest()
            events.append(RemoteEvent(
                external_id=key[:500], title=summary, description=description, location=location,
                start_time=start_text, end_time=end_text, is_all_day=1 if all_day else 0,
                etag=fingerprint, modified_at=modified_at, deleted=(status == "CANCELLED"),
                category="Calendar", read_only=True, transparency=transparency,
            ))
        except Exception:  # noqa: BLE001 - one malformed VEVENT must not sink the whole import
            skipped += 1
    return events, skipped


# ---------------------------------------------------------------------------
# generation
# ---------------------------------------------------------------------------

def _aware_utc(text):
    return datetime.strptime(str(text)[:19].replace("T", " "), "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)


def build_ics(events, calendar_name="Syllabix") -> bytes:
    """Local events -> VCALENDAR bytes. UIDs are stable (sp-<id>@smartplanner) so subscribers
    update instead of duplicating."""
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
        vevent.add("UID", f"sp-{row['id']}@smartplanner")
        vevent.add("DTSTAMP", now)
        vevent.add("SUMMARY", row["title"])
        if row["is_all_day"]:
            start = datetime.strptime(str(row["start_time"])[:10], "%Y-%m-%d").date()
            end = datetime.strptime(str(row["end_time"])[:10], "%Y-%m-%d").date()
            if end <= start:
                end = start + timedelta(days=1)
            vevent.add("DTSTART", start)
            vevent.add("DTEND", end)
        else:
            vevent.add("DTSTART", _aware_utc(row["start_time"]))
            vevent.add("DTEND", _aware_utc(row["end_time"]))
        if row.get("description"):
            vevent.add("DESCRIPTION", row["description"])
        if row.get("location"):
            vevent.add("LOCATION", row["location"])
        if row.get("category"):
            vevent.add("CATEGORIES", [row["category"]])
        updated = row.get("updated_at")
        if isinstance(updated, datetime):
            stamp = updated.replace(tzinfo=timezone.utc) if updated.tzinfo is None else updated
            vevent.add("LAST-MODIFIED", stamp)
            vevent.add("SEQUENCE", int(stamp.timestamp()) % (2 ** 31))
        cal.add_component(vevent)
    return cal.to_ical()


# ---------------------------------------------------------------------------
# provider (subscribed .ics URL: read-only, pulled on sync)
# ---------------------------------------------------------------------------

class IcsProvider(Provider):
    name = "ics"
    label = ".ics calendar"
    supports_push = False

    def pull(self, conn: Connection, window: Window) -> PullResult:
        if not conn.source_url:
            raise ProviderError("This calendar has no link to refresh from.", "no_source")
        text = safe_fetch(conn.source_url)
        events, _skipped = parse_ics(text, conn.user_tz, window)
        return PullResult(events=events, next_sync_token=None, full=True)



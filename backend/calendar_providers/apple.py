"""Apple iCloud Calendar provider over CalDAV (pull + push).

The student supplies their Apple ID and an *app-specific password*. Both are Fernet-encrypted
at rest (secret_box) in calendar_connections.credentials_enc, decrypted only for the duration
of an operation, and never logged or returned by any API.

external_id is the event's resource URL. Instances of recurring series share one resource, so
they are imported read-only with a '#<instance>' suffix: edits to those stay on SmartPlanner.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import icalendar

from . import ics as ics_module
from .base import (Connection, Provider, ProviderError, PullResult, PushResult, RemoteConflict,
                   RemoteEvent, RemoteGone, Window, all_day_bounds, naive_utc, parse_dt, utc_str)
from .caldav_client import CalDAVClient


def _client(conn: Connection) -> CalDAVClient:
    creds = conn.credentials or {}
    if not creds.get("username") or not creds.get("password"):
        raise ProviderError("Reconnect your iCloud calendar.", "reauth", needs_reauth=True)
    return CalDAVClient(creds["username"], creds["password"])


def discover(username: str, password: str):
    """Used by the connect form: validates the credentials and lists the account's calendars."""
    return CalDAVClient(username, password).discover_calendars()


def _aware(text):
    return datetime.strptime(str(text)[:19].replace("T", " "), "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)


def _apply(vevent, event: dict):
    """Write our editable fields onto a VEVENT, leaving every other property untouched."""
    def put(name, value):
        if name in vevent:
            del vevent[name]
        vevent.add(name, value)
    put("SUMMARY", event["title"])
    if event.get("description"):
        put("DESCRIPTION", event["description"])
    elif "DESCRIPTION" in vevent:
        del vevent["DESCRIPTION"]
    if event.get("location"):
        put("LOCATION", event["location"])
    elif "LOCATION" in vevent:
        del vevent["LOCATION"]
    if event.get("is_all_day"):
        start, end = all_day_bounds(event)
        put("DTSTART", datetime.strptime(start, "%Y-%m-%d").date())
        put("DTEND", datetime.strptime(end, "%Y-%m-%d").date())
    else:
        put("DTSTART", _aware(event["start_time"]))
        put("DTEND", _aware(event["end_time"]))
    now = datetime.now(timezone.utc)
    put("DTSTAMP", now)
    put("LAST-MODIFIED", now)
    put("SEQUENCE", int(vevent.get("SEQUENCE", 0) or 0) + 1)


class AppleProvider(Provider):
    name = "apple"
    label = "Apple iCloud"
    supports_push = True

    def pull(self, conn: Connection, window: Window) -> PullResult:
        client = _client(conn)
        events = []
        for resource_url, etag, ics_text in client.query_events(conn.external_calendar_id, window.start, window.end):
            try:
                parsed, _ = ics_module.parse_ics(ics_text, conn.user_tz, Window(window.start, window.end))
            except ProviderError:
                continue                                      # one unreadable resource doesn't block the rest
            single = len(parsed) == 1 and "#" not in parsed[0].external_id
            for remote in parsed:
                remote.external_id = resource_url if single else f"{resource_url}#{remote.external_id}"
                remote.etag = etag or remote.etag
                remote.read_only = not single
                remote.category = "iCloud"
                events.append(remote)
        return PullResult(events=events, next_sync_token=None, full=True)

    def push_create(self, conn: Connection, event: dict) -> PushResult:
        client = _client(conn)
        resource_url = conn.external_calendar_id.rstrip("/") + f"/{uuid.uuid4()}.ics"
        etag = client.put(resource_url, ics_module.build_ics([event], event["title"][:60] or "SmartPlanner"),
                          create=True)
        return PushResult(external_id=resource_url, etag=etag, modified_at=naive_utc(datetime.now(timezone.utc)))

    def push_update(self, conn: Connection, event: dict) -> PushResult:
        if "#" in event["external_id"]:
            raise ProviderError("Edits to one occurrence of a repeating event stay on SmartPlanner.", "read_only")
        client = _client(conn)
        text, remote_etag = client.get(event["external_id"])
        calendar = icalendar.Calendar.from_ical(text)
        vevent = next((c for c in calendar.walk("VEVENT")), None)
        if vevent is None:
            raise ProviderError("That iCloud event couldn't be read.", "bad_response")
        _apply(vevent, event)
        new_etag = client.put(event["external_id"], calendar.to_ical(), etag=event.get("etag") or remote_etag)
        return PushResult(external_id=event["external_id"], etag=new_etag, modified_at=naive_utc(datetime.now(timezone.utc)))

    def push_delete(self, conn: Connection, event: dict) -> None:
        if "#" in event["external_id"]:
            return                                             # series instances aren't ours to delete
        try:
            _client(conn).delete(event["external_id"], etag=event.get("etag"))
        except RemoteGone:
            return

    def fetch(self, conn: Connection, external_id: str):
        try:
            text, etag = _client(conn).get(external_id.split("#")[0])
        except RemoteGone:
            return None
        parsed, _ = ics_module.parse_ics(text, conn.user_tz, Window.default())
        if not parsed:
            return None
        remote = parsed[0]
        remote.external_id, remote.etag = external_id, etag or remote.etag
        return remote

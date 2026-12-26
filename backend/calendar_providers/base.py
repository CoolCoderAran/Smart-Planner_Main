"""Provider-agnostic calendar interface.

Every provider (Google, Microsoft, Apple/CalDAV, .ics) implements ``Provider`` and speaks in
``RemoteEvent`` objects whose times use the same representation as the ``events`` table:

    timed   'YYYY-MM-DD HH:MM:SS' in UTC
    all-day 'YYYY-MM-DD' (end exclusive)

Providers never touch the database. The engine (calendar_engine.py) owns persistence, the
conflict rules and the outbox, so the four providers stay small and independently testable.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

import requests

REFRESH_SKEW = timedelta(seconds=120)      # an access token is renewed this long before it runs out
DEFAULT_PAST_DAYS = 30
DEFAULT_FUTURE_DAYS = 180
HTTP_TIMEOUT = 20


# ---------------------------------------------------------------------------
# errors
# ---------------------------------------------------------------------------

class ProviderError(Exception):
    """A classified provider failure. Never carries secrets in ``message``.

    retryable     transient (network, 429, 5xx): leave the work queued, try again later
    needs_reauth  the credential is dead or lacks permission: stop and ask the student to reconnect
    """

    def __init__(self, message, code="provider_error", *, retryable=False, needs_reauth=False, status=None):
        super().__init__(message)
        self.message = message
        self.code = code
        self.retryable = retryable
        self.needs_reauth = needs_reauth
        self.status = status


class RemoteConflict(ProviderError):
    """The remote copy changed since the etag we hold (HTTP 412 / If-Match failed)."""

    def __init__(self, message="The event changed on the provider.", status=412):
        super().__init__(message, "conflict", status=status)


class RemoteGone(ProviderError):
    """The remote item no longer exists (404/410) when we tried to change it."""

    def __init__(self, message="The event no longer exists on the provider.", status=404):
        super().__init__(message, "gone", status=status)


# ---------------------------------------------------------------------------
# data
# ---------------------------------------------------------------------------

@dataclass
class RemoteEvent:
    external_id: str
    title: str = ""
    description: str = ""
    location: str = ""
    start_time: str = ""
    end_time: str = ""
    is_all_day: int = 0
    etag: Optional[str] = None
    modified_at: Optional[datetime] = None      # naive UTC, as stored in the DB
    deleted: bool = False
    category: str = "General"
    transparency: str = "opaque"                # "transparent" = free time (does not block study)


@dataclass
class PullResult:
    events: list = field(default_factory=list)
    next_sync_token: Optional[str] = None
    # True when ``events`` is the COMPLETE set inside the window (a full listing). The engine
    # then treats a previously-synced local event that is absent from it as deleted remotely ...
    full: bool = False
    # ... except these (ids, for a series without the "#instance"): they are there, but can't be read.
    unreadable: set = field(default_factory=set)


@dataclass
class PushResult:
    external_id: str
    etag: Optional[str] = None
    modified_at: Optional[datetime] = None


@dataclass
class Window:
    start: datetime
    end: datetime

    @classmethod
    def default(cls, now=None):
        now = now or datetime.now(timezone.utc)
        return cls(now - timedelta(days=DEFAULT_PAST_DAYS), now + timedelta(days=DEFAULT_FUTURE_DAYS))


@dataclass
class Connection:
    """A connection with its credentials decrypted, handed to a provider for one operation.

    ``save_tokens`` persists refreshed OAuth tokens (re-encrypted) so a silent refresh during
    a sync is never lost.
    """
    external_calendar_id: str
    access_token: Optional[str] = None
    refresh_token: Optional[str] = None
    token_expiry: Optional[datetime] = None            # naive UTC
    granted_scope: str = ""
    credentials: dict = field(default_factory=dict)    # apple: {"username", "password"}
    source_url: Optional[str] = None                   # ics subscription
    sync_token: Optional[str] = None
    user_tz: object = timezone.utc
    save_tokens: Optional[Callable] = None             # (access, refresh, expiry, scope) -> None


class Provider:
    """What the engine asks of a service. Every one can::

        pull(conn, window) -> PullResult

    and those whose connections may be written to (``calendar_connections.can_write``) also::

        push_create(conn, event) -> PushResult       push_delete(conn, event)
        push_update(conn, event) -> PushResult       fetch(conn, external_id) -> RemoteEvent or None

    ``event["creation_key"]`` (32 hex digits) is the same whenever ``push_create`` is asked for the same event. It has to
    find what an earlier attempt has created if only the answer to that got lost.
    """


# ---------------------------------------------------------------------------
# HTTP transport (swappable so tests can fake a provider without a network)
# ---------------------------------------------------------------------------

class _Transport:
    def request(self, method, url, adapter=None, **kwargs):
        kwargs.setdefault("timeout", HTTP_TIMEOUT)
        with requests.Session() as session:
            if adapter is not None:
                session.mount("https://", adapter)
                session.mount("http://", adapter)
            return session.request(method, url, **kwargs)


http = _Transport()


def guarded(call):
    """Run an HTTP call, turning network failures into retryable ProviderErrors."""
    try:
        return call()
    except requests.RequestException:
        raise ProviderError("Network error while contacting the calendar service.",
                            "network", retryable=True) from None


def tokens_from(resp, company):
    """What Google or Microsoft gives for the code of a sign-in, as a dict."""
    try:
        tokens = resp.json() if resp.status_code == 200 else None
    except ValueError:
        tokens = None
    if not isinstance(tokens, dict):
        raise ProviderError(f"{company} didn’t accept the login. Please try connecting again.", "oauth", status=resp.status_code)
    return tokens


class OAuthProvider(Provider):
    """Google and Microsoft: every call carries an access token, which has to be renewed about once an hour.

    A subclass says where (``_renewal() -> (address, fields to send besides the refresh token)``) and what an
    answer means (``_classify(response, conn)``)."""
    company = ""
    revoked = ()                # reasons after which only a new sign-in helps ...
    revoked_message = ""        # ... and what the student is told then

    def _refresh(self, conn: Connection) -> None:
        if not conn.refresh_token:
            raise ProviderError(f"{self.company} needs you to reconnect your calendar.", "reauth", needs_reauth=True)
        url, fields = self._renewal()
        resp = guarded(lambda: http.request("POST", url, data={
            **fields, "refresh_token": conn.refresh_token, "grant_type": "refresh_token"}))
        if resp.status_code == 200:
            data = resp.json()
            conn.access_token = data["access_token"]
            conn.token_expiry = naive_utc(datetime.now(timezone.utc) + timedelta(seconds=int(data.get("expires_in", 3600))))
            conn.refresh_token = data.get("refresh_token") or conn.refresh_token    # it may have been replaced
            conn.granted_scope = data.get("scope") or conn.granted_scope
            if conn.save_tokens:
                conn.save_tokens(conn.access_token, conn.refresh_token, conn.token_expiry, conn.granted_scope)
            return
        try:
            reason = resp.json().get("error", "")
        except ValueError:
            reason = ""
        if resp.status_code in (400, 401) and reason in self.revoked:
            raise ProviderError(self.revoked_message, "reauth", needs_reauth=True, status=resp.status_code)
        raise ProviderError(f"The login at {self.company} couldn’t be renewed just now.", "refresh_failed",
                            retryable=resp.status_code >= 500 or resp.status_code == 429, status=resp.status_code)

    def _request(self, conn: Connection, method: str, url: str, *, params=None, json=None, headers=None):
        """Authenticated call with silent refresh-on-401 and classified failures."""
        soon = datetime.now(timezone.utc).replace(tzinfo=None) + REFRESH_SKEW
        if not conn.access_token or (conn.token_expiry and conn.token_expiry <= soon):
            self._refresh(conn)
        for attempt in (1, 2):
            merged = {"Authorization": f"Bearer {conn.access_token}", **(headers or {})}
            resp = guarded(lambda: http.request(method, url, params=params, json=json, headers=merged))
            if resp.status_code == 401 and attempt == 1:
                self._refresh(conn)            # silent refresh, then retry once
                continue
            break
        return self._classify(resp, conn)


# ---------------------------------------------------------------------------
# time helpers
# ---------------------------------------------------------------------------

def naive_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).replace(tzinfo=None, microsecond=0)


def all_day_bounds(event: dict):
    """(start_date, end_date_exclusive) for an all-day event; guarantees end > start."""
    start = str(event["start_time"])[:10]
    end = str(event["end_time"])[:10]
    if end <= start:
        end = (datetime.strptime(start, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
    return start, end


# ---------------------------------------------------------------------------
# secrets never reach stored errors / logs
# ---------------------------------------------------------------------------

_REDACT = [
    (re.compile(r"(?i)(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}"), r"\1 [redacted]"),
    (re.compile(r"(?i)((?:access|refresh|id)_token|client_secret|password|authorization|code_verifier)([\"'\s:=]+)[^\s\"',&}]{4,}"), r"\1\2[redacted]"),
    (re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]*"), "[redacted-jwt]"),
    (re.compile(r"\b[A-Za-z0-9_-]{40,}\b"), "[redacted]"),
]


def redact(text) -> str:
    """Take out what looks like a token, a password or a key."""
    for pattern, replacement in _REDACT:
        text = pattern.sub(replacement, text)
    return text


def sanitize_error(text, *secrets, limit=300) -> str:
    """Make provider/server text safe to store or show: strips tokens, passwords, JWTs, long
    opaque strings and any explicitly supplied secret values; collapses whitespace; truncates."""
    out = " ".join(str(text or "").split())
    for secret in secrets:
        if secret and len(str(secret)) >= 4:
            out = out.replace(str(secret), "[redacted]")
    return redact(out)[:limit]


class SyncTokenExpired(ProviderError):
    """The provider no longer honours our incremental sync token (Google 410 Gone, Graph
    syncStateNotFound). The engine falls back to a full resync."""

    def __init__(self, message="The incremental sync token expired.", status=410):
        super().__init__(message, "sync_token_expired", status=status)

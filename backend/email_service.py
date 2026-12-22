"""Transactional email + newsletter contact sync (Resend) and signed tokens.

One path for everything
-----------------------
Every outbound message goes through ``_queue_email`` and every Resend call runs
in ``_run_in_background``, so request handlers only pay for rendering a template
and starting a daemon thread (no network I/O on the request path).

Rules this module holds to
--------------------------
* Nothing here may ever break a request. Public helpers catch their own
  exceptions, log, and return ``False``.
* Threads never touch ``current_app``/``request``: URLs and bodies are built in
  the request thread and handed to the worker as plain data.
* Email is optional. Without ``RESEND_API_KEY`` *and* ``RESEND_FROM_EMAIL`` the
  helpers log a warning and return ``False``. Outside production they also log
  the generated verification / reset / unsubscribe link so local and test
  flows stay usable. In production the link is never logged.

Environment
-----------
RESEND_API_KEY       Resend API key.
RESEND_FROM_EMAIL    Sender, e.g. "Syllabix <hello@yourdomain.com>".
                     (``RESEND_FROM`` is accepted as a legacy alias.)
RESEND_AUDIENCE_ID   Optional Resend audience for newsletter contacts.
APP_BASE_URL         Public origin used in emailed links, e.g. "https://your-app.com".
                     Needed in production (on Render, RENDER_EXTERNAL_URL is enough).
EMAIL_SEND_SYNC=1    Run sends inline (tests only).
"""
from __future__ import annotations

import hashlib
import logging
import os
import threading
from typing import Callable, Optional, Tuple

from flask import current_app, has_request_context, render_template, request
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

import config
import throttle

logger = logging.getLogger("syllabix.email")

# Legacy salts from before the Syllabix rename. Keep them: changing a salt invalidates
# every link already sent (including newsletter unsubscribe links).
VERIFY_SALT = "smartplanner-email-verify-v1"
RESET_SALT = "smartplanner-password-reset-v1"
UNSUBSCRIBE_SALT = "smartplanner-newsletter-unsubscribe-v1"

VERIFY_MAX_AGE_SECONDS = 48 * 60 * 60   # verification links: 48 hours
RESET_MAX_AGE_SECONDS = 60 * 60         # password-reset links: 1 hour
SEND_TIMEOUT_SECONDS = 5

_warned_unconfigured = False


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

def _api_key() -> str:
    return os.environ.get("RESEND_API_KEY", "").strip()


def _from_address() -> str:
    return (os.environ.get("RESEND_FROM_EMAIL", "").strip()
            or os.environ.get("RESEND_FROM", "").strip())


def is_configured() -> bool:
    """True only when both the API key and a sender address are set."""
    return bool(_api_key() and _from_address())


def _base_url() -> str:
    """What every emailed link starts with. In production never the request's Host header: whoever asks for
    a password reset chooses that, and the link goes to the owner of the account."""
    base = config.base_url()
    if not base and config.is_production():
        raise RuntimeError("Set APP_BASE_URL: emails need links to this site.")
    if not base and has_request_context():
        base = request.url_root.rstrip("/")
    return base


def _resend():
    """Return the configured ``resend`` module, or None if unavailable."""
    try:
        import resend  # lazy: the app boots even if the package is missing
    except ImportError:
        logger.warning("The 'resend' package is not installed; email is disabled.")
        return None
    resend.api_key = _api_key()
    resend.default_http_client = resend.RequestsClient(timeout=SEND_TIMEOUT_SECONDS)
    return resend


# ---------------------------------------------------------------------------
# Background execution
# ---------------------------------------------------------------------------

_pending: set = set()
_pending_lock = threading.Lock()


def _run_in_background(label: str, fn: Callable, *args) -> Optional[threading.Thread]:
    """Run ``fn(*args)`` on a daemon thread; failures are logged, never raised."""

    def runner():
        try:
            fn(*args)
        except Exception:  # noqa: BLE001 - background work must never propagate
            logger.warning("Background email task %r failed.", label, exc_info=True)
        finally:
            with _pending_lock:
                _pending.discard(threading.current_thread())

    if os.environ.get("EMAIL_SEND_SYNC") == "1":
        runner()
        return None

    thread = threading.Thread(target=runner, name=f"email-{label}", daemon=True)
    with _pending_lock:
        _pending.add(thread)
    thread.start()
    return thread


def wait_for_pending(timeout: float = 10.0) -> None:
    """Block until queued sends finish. For tests and graceful shutdown only."""
    with _pending_lock:
        threads = list(_pending)
    for thread in threads:
        thread.join(timeout)


# ---------------------------------------------------------------------------
# Sending
# ---------------------------------------------------------------------------

def _log_unconfigured(kind: str, to: str, link: Optional[str]) -> None:
    global _warned_unconfigured
    missing = [n for n, v in (("RESEND_API_KEY", _api_key()),
                              ("RESEND_FROM_EMAIL", _from_address())) if not v]
    if not _warned_unconfigured:
        logger.warning("Email is not configured (missing %s); messages are not sent.",
                       ", ".join(missing))
        _warned_unconfigured = True
    if link and not config.is_production():
        # WARNING level on purpose: the default logging config hides INFO.
        logger.warning("DEV EMAIL (not sent) [%s] to=%s link=%s", kind, to, link)


def _post_email(payload: dict) -> None:
    resend = _resend()
    if resend is not None:
        resend.Emails.send(payload)


def _queue_email(kind: str, to: str, subject: str, html: str, text: str, *,
                 link: Optional[str] = None, headers: Optional[dict] = None) -> bool:
    """Queue one message. Returns True if handed to the background sender."""
    if not is_configured():
        _log_unconfigured(kind, to, link)
        return False

    payload = {
        "from": _from_address(),
        "to": [to],
        "subject": subject,
        "html": html,
        "text": text,
    }
    if headers:
        payload["headers"] = headers
    _run_in_background(kind, _post_email, payload)
    return True


def _render(name: str, **context) -> Tuple[str, str]:
    """Render ``templates/email/<name>.html`` and its plain-text twin."""
    base = _base_url()
    # Absolute URL so mail clients can fetch the logo; empty -> template falls back to a plain tile.
    context.setdefault("logo_url", f"{base}/static/icon-192.png" if base else "")
    return (render_template(f"email/{name}.html", **context),
            render_template(f"email/{name}.txt", **context))


# ---------------------------------------------------------------------------
# Signed tokens (itsdangerous)
# ---------------------------------------------------------------------------

def _serializer(salt: str) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(current_app.secret_key, salt=salt)


def _load(salt: str, token: str, max_age: Optional[int]):
    try:
        return "ok", _serializer(salt).loads(token, max_age=max_age)
    except SignatureExpired:
        return "expired", None
    except BadSignature:
        return "invalid", None


# -- email verification (48h)

def make_verification_token(email: str) -> str:
    return _serializer(VERIFY_SALT).dumps({"email": email.strip().lower()})


def read_verification_token(token: str) -> Tuple[str, Optional[str]]:
    """Return ``(status, email)``; status is "ok", "expired" or "invalid"."""
    status, payload = _load(VERIFY_SALT, token, VERIFY_MAX_AGE_SECONDS)
    if status != "ok":
        return status, None
    email = payload.get("email") if isinstance(payload, dict) else None
    if not isinstance(email, str) or not email:
        return "invalid", None
    return "ok", email.strip().lower()


def verification_wait(user_id: int) -> int:
    """0 if this account may be sent a verification email now (which takes the slot), else the seconds to wait:
    one a minute and five an hour."""
    return throttle.acquire(("verify_resend_min", user_id, 1, 60), ("verify_resend", user_id, 5, 60 * 60))


def verification_url(email: str) -> str:
    return f"{_base_url()}/verify-email/{make_verification_token(email)}"


# -- password reset (1h, single use)

def password_fingerprint(password_hash: str, email: str = "") -> str:
    """Short keyed digest of the current hash and address: once either changes, every outstanding reset link
    stops matching. That makes links single-use, and proof of control over exactly this address."""
    material = f"{current_app.secret_key}|pwreset|{password_hash}|{(email or '').strip().lower()}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:20]


def make_reset_token(user_id: int, password_hash: str, email: str = "") -> str:
    return _serializer(RESET_SALT).dumps({"uid": int(user_id),
                                          "fp": password_fingerprint(password_hash, email)})


def read_reset_token(token: str) -> Tuple[str, Optional[int], Optional[str]]:
    """Return ``(status, user_id, fingerprint)``."""
    status, payload = _load(RESET_SALT, token, RESET_MAX_AGE_SECONDS)
    if status != "ok":
        return status, None, None
    if not isinstance(payload, dict) or "uid" not in payload or "fp" not in payload:
        return "invalid", None, None
    try:
        return "ok", int(payload["uid"]), str(payload["fp"])
    except (TypeError, ValueError):
        return "invalid", None, None


def reset_url(user_id: int, password_hash: str, email: str) -> str:
    return f"{_base_url()}/reset-password/{make_reset_token(user_id, password_hash, email)}"


# -- newsletter unsubscribe (no expiry: an old email must still opt out)

def make_unsubscribe_token(email: str) -> str:
    return _serializer(UNSUBSCRIBE_SALT).dumps({"email": email.strip().lower()})


def read_unsubscribe_token(token: str) -> Tuple[str, Optional[str]]:
    status, payload = _load(UNSUBSCRIBE_SALT, token, None)
    if status != "ok":
        return status, None
    email = payload.get("email") if isinstance(payload, dict) else None
    if not isinstance(email, str) or not email:
        return "invalid", None
    return "ok", email.strip().lower()


def unsubscribe_url(email: str) -> str:
    return f"{_base_url()}/unsubscribe/{make_unsubscribe_token(email)}"


# ---------------------------------------------------------------------------
# The three transactional emails
# ---------------------------------------------------------------------------

def send_welcome_and_verification_email(user_email: str, *, newsletter: bool = False) -> bool:
    """Welcome message with the email-verification link.

    ``newsletter=True`` adds a line confirming the newsletter opt-in plus an
    unsubscribe link, so a signup that ticked the box gets one email, not two.
    Never raises. Returns True when the message was queued for sending.
    """
    try:
        email = (user_email or "").strip().lower()
        if not email:
            return False
        link = verification_url(email)
        html, text = _render(
            "welcome_verify",
            cta_url=link,
            unsubscribe_url=unsubscribe_url(email) if newsletter else None,
        )
        return _queue_email("welcome-verify", email,
                            "Welcome to Syllabix: confirm your email",
                            html, text, link=link)
    except Exception:  # noqa: BLE001
        logger.warning("Could not prepare welcome/verification email.", exc_info=True)
        return False


def send_password_reset_email(user_email: str, user_id: int, password_hash: str) -> bool:
    """Password-reset link (valid for 1 hour, single use). Never raises."""
    try:
        email = (user_email or "").strip().lower()
        if not email:
            return False
        link = reset_url(user_id, password_hash, email)
        html, text = _render("password_reset", cta_url=link)
        return _queue_email("password-reset", email,
                            "Reset your Syllabix password",
                            html, text, link=link)
    except Exception:  # noqa: BLE001
        logger.warning("Could not prepare password-reset email.", exc_info=True)
        return False


def send_newsletter_welcome_email(user_email: str) -> bool:
    """Confirmation of a newsletter opt-in, with one-click unsubscribe headers."""
    try:
        email = (user_email or "").strip().lower()
        if not email:
            return False
        link = unsubscribe_url(email)
        html, text = _render("newsletter_welcome", unsubscribe_url=link)
        return _queue_email(
            "newsletter-welcome", email,
            "You’re on the list: weekly study tactics from Syllabix",
            html, text, link=link,
            headers={
                "List-Unsubscribe": f"<{link}>",
                "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
            },
        )
    except Exception:  # noqa: BLE001
        logger.warning("Could not prepare newsletter welcome email.", exc_info=True)
        return False


# ---------------------------------------------------------------------------
# Newsletter contacts (Resend audience)
# ---------------------------------------------------------------------------

def _post_contact(email: str, subscribed: bool, audience_id: str) -> None:
    resend = _resend()
    if resend is None:
        return
    params = {"email": email, "unsubscribed": not subscribed}
    if audience_id:
        params["audience_id"] = audience_id
    try:
        if subscribed:
            resend.Contacts.create(params)
        else:
            resend.Contacts.update(params)
    except Exception:  # noqa: BLE001 - already exists / doesn't exist yet: try the other call
        if subscribed:
            resend.Contacts.update(params)
        else:
            resend.Contacts.create(params)


def _delete_contact(email: str, audience_id: str) -> None:
    """Remove ``email`` from Resend Contacts (the audience when one is configured,
    otherwise the global contact list). Runs on the background thread."""
    resend = _resend()
    if resend is None:
        return
    params = {"email": email}
    if audience_id:
        params["audience_id"] = audience_id
    try:
        resend.Contacts.remove(**params)
    except Exception as exc:  # noqa: BLE001
        # Most people never opted in, so "contact not found" is the normal case.
        # Anything else is logged (without the address) and never raised: account
        # deletion must not depend on a third party being reachable.
        status = getattr(exc, "code", None) or getattr(exc, "status_code", None)
        if status == 404 or "not found" in str(exc).lower():
            logger.info("No Resend contact to remove for a deleted account.")
        else:
            logger.warning("Could not remove a deleted account from Resend Contacts: %s",
                           type(exc).__name__)


def remove_newsletter_contact(email: str) -> bool:
    """Erase an address from Resend Contacts in the background.

    Called when an account is deleted so the Privacy Policy's promise holds.
    Never raises; returns True when the removal was queued.
    """
    try:
        email = (email or "").strip().lower()
        if not email:
            return False
        if not is_configured():
            _log_unconfigured("contact-remove", email, None)
            return False
        audience_id = os.environ.get("RESEND_AUDIENCE_ID", "").strip()
        _run_in_background("contact-remove", _delete_contact, email, audience_id)
        return True
    except Exception:  # noqa: BLE001
        logger.warning("Could not queue Resend contact removal.", exc_info=True)
        return False


def sync_newsletter_contact(email: str, subscribed: bool = True) -> bool:
    """Mirror an opt-in/opt-out to Resend Contacts in the background."""
    try:
        email = (email or "").strip().lower()
        if not email:
            return False
        if not is_configured():
            _log_unconfigured("newsletter-contact", email, None)
            return False
        audience_id = os.environ.get("RESEND_AUDIENCE_ID", "").strip()
        _run_in_background("newsletter-contact", _post_contact, email, subscribed, audience_id)
        return True
    except Exception:  # noqa: BLE001
        logger.warning("Could not queue newsletter contact sync.", exc_info=True)
        return False





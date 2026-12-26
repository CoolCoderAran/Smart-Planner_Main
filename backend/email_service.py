"""Transactional email (SMTP or Resend), newsletter contact sync (Resend) and signed tokens.

One path for everything
-----------------------
Every outbound message goes through ``_queue_email`` and every network call runs
in ``run_in_background``, so request handlers only pay for rendering a template
and starting a daemon thread (no network I/O on the request path).

Rules this module holds to
--------------------------
* Nothing here may ever break a request. Public helpers catch their own
  exceptions, log, and return ``False``.
* Threads never touch ``current_app``/``request``: URLs and bodies are built in
  the request thread and handed to the worker as plain data. (A password reset
  runs in the background as a whole, with a copy of its request.)
* Email is optional. Without a sender *and* an SMTP server or a Resend key the
  helpers log a warning and return ``False``. Outside production they also log
  the generated verification / unsubscribe link so local flows stay usable.
  In production no link is logged, and a password-reset link never is.

Environment
-----------
EMAIL_FROM           Sender, e.g. "Syllabix <hello@yourdomain.com>".
                     (``RESEND_FROM_EMAIL`` and ``RESEND_FROM`` are older names.)
SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASS
                     The mail server; without a host, Resend is used.
RESEND_API_KEY       Resend API key.
RESEND_AUDIENCE_ID   Optional Resend audience for newsletter contacts.
APP_BASE_URL         Public origin used in emailed links, e.g. "https://your-app.com".
                     Needed in production (on Render, RENDER_EXTERNAL_URL is enough).
EMAIL_SEND_SYNC=1    Run sends inline (tests only).
"""
from __future__ import annotations

import logging
import smtplib
import ssl
import threading
from email import policy
from email.message import EmailMessage
from email.utils import formatdate, make_msgid, parseaddr
from typing import Callable, Optional, Tuple

from flask import current_app, has_request_context, render_template, request
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

import config
import password_reset
import throttle

logger = logging.getLogger("syllabix.email")

# Legacy salts from before the Syllabix rename. Keep them: changing a salt invalidates
# every link already sent (including newsletter unsubscribe links).
VERIFY_SALT = "smartplanner-email-verify-v1"
UNSUBSCRIBE_SALT = "smartplanner-newsletter-unsubscribe-v1"
RESTORE_SALT = "syllabix-address-restore-v1"

VERIFY_MAX_AGE_SECONDS = 48 * 60 * 60   # verification links: 48 hours
RESTORE_DAYS = 7                        # so long the old address can take a change of address back
NOWHERE = ".invalid"                    # no mail can reach such an address (RFC 2606): what guests of the demo have
SEND_TIMEOUT_SECONDS = 5
SMTP_TIMEOUT_SECONDS = 15               # for each step; many mail servers let new clients wait a few seconds

_warned_unconfigured = False


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def is_configured() -> bool:
    """True only when there is a sender address and a way to send."""
    return bool(config.mail_sender() and (config.smtp_server().host or config.resend_api_key()))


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
    """The ``resend`` module with our key; loaded when the first mail goes out."""
    import resend
    resend.api_key = config.resend_api_key()
    resend.default_http_client = resend.RequestsClient(timeout=SEND_TIMEOUT_SECONDS)
    return resend


# ---------------------------------------------------------------------------
# Background execution
# ---------------------------------------------------------------------------

_pending: set = set()
_pending_lock = threading.Lock()


def run_in_background(label: str, fn: Callable, *args) -> Optional[threading.Thread]:
    """Run ``fn(*args)`` on a daemon thread; failures are logged, never raised."""

    def runner():
        try:
            fn(*args)
        except Exception as exc:  # noqa: BLE001 - background work must never propagate
            # Not the message: a server's answer may repeat the recipient or parts of the mail.
            logger.warning("Background email task %r failed: %s %s", label, type(exc).__name__,
                           getattr(exc, "smtp_code", None) or getattr(exc, "code", None) or "")
        finally:
            with _pending_lock:
                _pending.discard(threading.current_thread())

    if config.send_mail_at_once() or threading.current_thread() in _pending:     # already in the background
        runner()
        return None

    thread = threading.Thread(target=runner, name=f"email-{label}", daemon=True)
    with _pending_lock:
        _pending.add(thread)
    try:
        thread.start()
    except RuntimeError:                # the machine has no thread to spare: this one will never take itself off the list
        with _pending_lock:
            _pending.discard(thread)
        raise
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
    missing = [n for n, v in (("RESEND_API_KEY or SMTP_HOST", config.resend_api_key() or config.smtp_server().host),
                              ("RESEND_FROM_EMAIL or EMAIL_FROM", config.mail_sender())) if not v]
    if missing and not _warned_unconfigured:
        logger.warning("Email is not configured (missing %s); messages are not sent.",
                       ", ".join(missing))
        _warned_unconfigured = True
    if link and not config.is_production():
        # WARNING level on purpose: the default logging config hides INFO.
        logger.warning("DEV EMAIL (not sent) [%s] to=%s link=%s", kind, to, link)


def _nobody_there(email: str) -> bool:
    """The last line of defence for the demo: whoever asks, and for whatever reason, nothing leaves for one of its guests."""
    return email.strip().lower().endswith(NOWHERE)


def _send_by_smtp(server: config.SmtpServer, payload: dict) -> None:
    message = EmailMessage()
    message["From"], message["To"], message["Subject"] = payload["from"], ", ".join(payload["to"]), payload["subject"]
    message["Date"] = formatdate()
    message["Message-ID"] = make_msgid(domain=parseaddr(payload["from"])[1].rpartition("@")[2] or "localhost")
    for name, value in payload.get("headers", {}).items():
        message[name] = value
    message.set_content(payload["text"])
    message.add_alternative(payload["html"], subtype="html")

    context, encrypted = ssl.create_default_context(), server.port == 465
    options = {"timeout": SMTP_TIMEOUT_SECONDS, **({"context": context} if encrypted else {})}
    with (smtplib.SMTP_SSL if encrypted else smtplib.SMTP)(server.host, server.port, **options) as smtp:
        if not encrypted:
            smtp.ehlo()
            if smtp.has_extn("starttls"):
                smtp.starttls(context=context)
            elif server.user or config.is_production():
                raise smtplib.SMTPNotSupportedError("The mail server doesn't offer STARTTLS.")
        if server.user:
            smtp.login(server.user, server.password)
        # Long lines: folding would break the address in List-Unsubscribe.
        smtp.sendmail(payload["from"], payload["to"], message.as_bytes(policy=policy.SMTP.clone(max_line_length=998)))


def _post_email(payload: dict) -> None:
    server = config.smtp_server()
    if server.host:
        _send_by_smtp(server, payload)
        return
    _resend().Emails.send(payload)


def _queue_email(kind: str, to: str, subject: str, html: str, text: str, *,
                 link: Optional[str] = None, headers: Optional[dict] = None) -> bool:
    """Queue one message. Returns True if handed to the background sender."""
    if _nobody_there(to):
        return False
    if not is_configured():
        _log_unconfigured(kind, to, link)
        return False

    payload = {
        "from": config.mail_sender(),
        "to": [to],
        "subject": subject,
        "html": html,
        "text": text,
    }
    if headers:
        payload["headers"] = headers
    run_in_background(kind, _post_email, payload)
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


def _read_address(salt: str, token: str, max_age: Optional[int]) -> Tuple[str, Optional[str]]:
    """Return ``(status, email)``; status is "ok", "expired" or "invalid"."""
    status, payload = _load(salt, token, max_age)
    if status != "ok":
        return status, None
    email = payload.get("email") if isinstance(payload, dict) else None
    if not isinstance(email, str) or not email:
        return "invalid", None
    return "ok", email.strip().lower()


# -- email verification (48h)

def make_verification_token(email: str) -> str:
    return _serializer(VERIFY_SALT).dumps({"email": email.strip().lower()})


def read_verification_token(token: str) -> Tuple[str, Optional[str]]:
    return _read_address(VERIFY_SALT, token, VERIFY_MAX_AGE_SECONDS)


def verification_wait(user_id: int) -> int:
    """0 if this account may be sent a verification email now (which takes the slot), else the seconds to wait:
    one a minute and five an hour."""
    return throttle.acquire(("verify_resend_min", user_id, 1, 60), ("verify_resend", user_id, 5, 60 * 60))


def verification_url(email: str) -> str:
    return f"{_base_url()}/verify-email/{make_verification_token(email)}"


# -- "this wasn't me", from the old address after a change of address

def make_restore_token(user_id: int, email: str) -> str:
    return _serializer(RESTORE_SALT).dumps({"id": user_id, "email": email.strip().lower()})


def read_restore_token(token: str) -> Tuple[str, Optional[dict]]:
    """``("ok", {id, email})``, else "expired" or "invalid" and None."""
    return _load(RESTORE_SALT, token, RESTORE_DAYS * 24 * 60 * 60)


# -- newsletter unsubscribe (no expiry: an old email must still opt out)

def make_unsubscribe_token(email: str) -> str:
    return _serializer(UNSUBSCRIBE_SALT).dumps({"email": email.strip().lower()})


def read_unsubscribe_token(token: str) -> Tuple[str, Optional[str]]:
    return _read_address(UNSUBSCRIBE_SALT, token, None)


def unsubscribe_url(email: str) -> str:
    return f"{_base_url()}/unsubscribe/{make_unsubscribe_token(email)}"


# ---------------------------------------------------------------------------
# The transactional emails
# ---------------------------------------------------------------------------

def send_welcome_and_verification_email(user_email: str, *, newsletter: bool = False) -> bool:
    """Welcome message with the email-verification link.

    ``newsletter=True`` adds a line confirming the newsletter opt-in plus an
    unsubscribe link, so a signup that ticked the box gets one email, not two.
    Never raises. Returns True when the message was queued for sending.
    """
    try:
        email = user_email.strip().lower()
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


def send_verification_email(email: str) -> bool:
    """The link that confirms an address, for an account that exists already. Never raises. True if it was queued."""
    try:
        link = verification_url(email)
        html, text = _render("verify_address", cta_url=link)
        return _queue_email("verify", email, "Confirm your email address", html, text, link=link)
    except Exception:  # noqa: BLE001
        logger.warning("Could not prepare verification email.", exc_info=True)
        return False


def send_address_changed_email(user_id: int, old: str, new: str) -> bool:
    """Tells the old address that the account has a new one, with a link for somebody who didn't do that. Never raises, and never
    logs the link."""
    try:
        html, text = _render("address_changed", new_address=new, days=RESTORE_DAYS,
                             cta_url=f"{_base_url()}/restore-address/{make_restore_token(user_id, old)}")
        return _queue_email("address-changed", old, "Your Syllabix email address was changed", html, text)
    except Exception:  # noqa: BLE001
        logger.warning("Could not prepare the notice about a new address.", exc_info=True)
        return False


def send_password_reset_email(email: str, token: str) -> bool:
    """The link for a token of ``password_reset.issue``. Never raises, and never logs the link."""
    try:
        html, text = _render("password_reset", cta_url=f"{_base_url()}/reset-password/{token}",
                             minutes=password_reset.MINUTES)
        return _queue_email("password-reset", email, "Reset your Syllabix password", html, text)
    except Exception:  # noqa: BLE001
        logger.warning("Could not prepare password-reset email.", exc_info=True)
        return False


def send_newsletter_welcome_email(email: str) -> bool:
    """Confirmation of a newsletter opt-in, with one-click unsubscribe headers."""
    try:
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


def _change_contact(kind: str, change: Callable, email: str, *args) -> bool:
    """Queue a change of the contact list. Never raises; returns True when it was queued."""
    if _nobody_there(email):
        return False
    if not (is_configured() and config.resend_api_key()):
        _log_unconfigured(kind, email, None)
        return False
    try:
        run_in_background(kind, change, email, *args, config.resend_audience())
        return True
    except RuntimeError:                            # no thread to be had
        logger.warning("Could not queue a change of the Resend contacts.", exc_info=True)
        return False


def remove_newsletter_contact(email: str) -> bool:
    """Erase an address from Resend Contacts: called when an account is deleted, so the Privacy Policy's promise holds."""
    return _change_contact("contact-remove", _delete_contact, email)


def sync_newsletter_contact(email: str, subscribed: bool) -> bool:
    """Mirror an opt-in/opt-out to Resend Contacts."""
    return _change_contact("newsletter-contact", _post_contact, email, subscribed)

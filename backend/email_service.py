"""Transactional email + newsletter contact sync (Resend) and verification tokens.

Design rules
------------
* Nothing in here may ever break a request. Every network path catches its own
  exceptions, logs, and returns ``False``.
* ``RESEND_API_KEY`` is optional. When it is unset the helpers log a warning and
  return ``False`` so local development and tests never crash.
* Verification is *deferred*: sign-up logs the user in immediately; the emailed
  link merely flips ``users.email_verified`` later.

Environment
-----------
RESEND_API_KEY      Resend API key (optional; email is skipped without it).
RESEND_FROM         Sender, e.g. "SmartPlanner <hello@yourdomain.com>".
                    Defaults to Resend's sandbox sender, which can only deliver
                    to the Resend account owner until a domain is verified.
RESEND_AUDIENCE_ID  Optional Resend audience for newsletter contacts.
APP_BASE_URL        Public origin used in emailed links, e.g.
                    "https://smart-planner-wmjd.onrender.com". Falls back to the
                    current request's origin.
"""
from __future__ import annotations

import html
import logging
import os
from typing import Optional, Tuple

from flask import current_app, has_request_context, request
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

logger = logging.getLogger("smartplanner.email")

VERIFY_SALT = "smartplanner-email-verify-v1"
VERIFY_MAX_AGE_SECONDS = 48 * 60 * 60  # links stay valid for 48 hours
DEFAULT_FROM = "SmartPlanner <onboarding@resend.dev>"
SEND_TIMEOUT_SECONDS = 5

_warned_missing_key = False


# ---------------------------------------------------------------------------
# Configuration helpers
# ---------------------------------------------------------------------------

def _api_key() -> str:
    return os.environ.get("RESEND_API_KEY", "").strip()


def is_configured() -> bool:
    return bool(_api_key())


def _warn_missing_key_once(action: str) -> None:
    global _warned_missing_key
    if not _warned_missing_key:
        logger.warning(
            "RESEND_API_KEY is not set; skipping %s. Signups still work; "
            "set RESEND_API_KEY to enable email.",
            action,
        )
        _warned_missing_key = True


def _resend():
    """Return the configured ``resend`` module, or None if unavailable."""
    try:
        import resend  # imported lazily so the app boots without the package
    except ImportError:
        logger.warning("The 'resend' package is not installed; email is disabled.")
        return None
    resend.api_key = _api_key()
    resend.default_http_client = resend.RequestsClient(timeout=SEND_TIMEOUT_SECONDS)
    return resend


def _base_url() -> str:
    configured = os.environ.get("APP_BASE_URL", "").strip().rstrip("/")
    if configured:
        return configured
    if has_request_context():
        return request.url_root.rstrip("/")
    return ""


# ---------------------------------------------------------------------------
# Signed, expiring verification tokens
# ---------------------------------------------------------------------------

def _serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(current_app.secret_key, salt=VERIFY_SALT)


def make_verification_token(email: str) -> str:
    return _serializer().dumps({"email": email.strip().lower()})


def read_verification_token(token: str) -> Tuple[str, Optional[str]]:
    """Return ``(status, email)`` where status is "ok", "expired" or "invalid"."""
    try:
        payload = _serializer().loads(token, max_age=VERIFY_MAX_AGE_SECONDS)
    except SignatureExpired:
        return "expired", None
    except BadSignature:
        return "invalid", None
    email = payload.get("email") if isinstance(payload, dict) else None
    if not isinstance(email, str) or not email:
        return "invalid", None
    return "ok", email.strip().lower()


def verification_url(email: str) -> str:
    return f"{_base_url()}/verify-email/{make_verification_token(email)}"


# ---------------------------------------------------------------------------
# Welcome + verification email
# ---------------------------------------------------------------------------

def _welcome_html(verify_link: str) -> str:
    link = html.escape(verify_link, quote=True)
    return f"""\
<!doctype html>
<html><body style="margin:0;padding:0;background:#09090B;">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#09090B;padding:40px 16px;">
    <tr><td align="center">
      <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:480px;background:#111114;border:1px solid #26262b;border-radius:16px;">
        <tr><td style="padding:36px 32px;font-family:-apple-system,'Segoe UI',Helvetica,Arial,sans-serif;color:#A1A1AA;font-size:15px;line-height:1.65;">
          <p style="margin:0 0 20px;font-size:15px;font-weight:600;color:#FAFAFA;letter-spacing:-0.01em;">SmartPlanner</p>
          <h1 style="margin:0 0 12px;font-size:24px;line-height:1.2;font-weight:700;color:#FAFAFA;letter-spacing:-0.02em;">Welcome aboard.</h1>
          <p style="margin:0 0 24px;">Your account is ready, so you can start planning right away. Confirm your email so we can reach you about your account.</p>
          <p style="margin:0 0 24px;"><a href="{link}" style="display:inline-block;background:#FAFAFA;color:#09090B;text-decoration:none;font-weight:600;font-size:14px;padding:12px 20px;border-radius:10px;">Confirm my email</a></p>
          <p style="margin:0 0 6px;font-size:13px;">Or paste this link into your browser:</p>
          <p style="margin:0 0 24px;font-size:12px;word-break:break-all;"><a href="{link}" style="color:#C7D2FE;">{link}</a></p>
          <p style="margin:0;font-size:12px;color:#71717A;">This link expires in 48 hours. If you didn&rsquo;t create a SmartPlanner account, you can ignore this email.</p>
        </td></tr>
      </table>
    </td></tr>
  </table>
</body></html>"""


def _welcome_text(verify_link: str) -> str:
    return (
        "Welcome to SmartPlanner.\n\n"
        "Your account is ready, so you can start planning right away. "
        "Confirm your email so we can reach you about your account:\n\n"
        f"{verify_link}\n\n"
        "This link expires in 48 hours. If you didn't create a SmartPlanner "
        "account, you can ignore this email.\n"
    )


def send_welcome_and_verification_email(user_email: str) -> bool:
    """Send the welcome message containing the email-verification link.

    Never raises. Returns True only if Resend accepted the message.
    """
    try:
        email = (user_email or "").strip().lower()
        if not email:
            return False

        link = verification_url(email)

        if not is_configured():
            _warn_missing_key_once("the welcome/verification email")
            if os.environ.get("FLASK_ENV") != "production":
                # Convenient for local testing; never logged in production.
                logger.info("Local dev verification link for %s: %s", email, link)
            return False

        resend = _resend()
        if resend is None:
            return False

        resend.Emails.send({
            "from": os.environ.get("RESEND_FROM", "").strip() or DEFAULT_FROM,
            "to": [email],
            "subject": "Welcome to SmartPlanner: confirm your email",
            "html": _welcome_html(link),
            "text": _welcome_text(link),
        })
        return True
    except Exception:  # noqa: BLE001 - email must never break sign-up
        logger.warning("Could not send welcome/verification email.", exc_info=True)
        return False


# ---------------------------------------------------------------------------
# Newsletter contacts
# ---------------------------------------------------------------------------

def sync_newsletter_contact(email: str) -> bool:
    """Add ``email`` to Resend Contacts. Never raises; no-op without an API key."""
    try:
        email = (email or "").strip().lower()
        if not email:
            return False

        if not is_configured():
            _warn_missing_key_once("newsletter contact sync")
            return False

        resend = _resend()
        if resend is None:
            return False

        params = {"email": email, "unsubscribed": False}
        audience_id = os.environ.get("RESEND_AUDIENCE_ID", "").strip()
        if audience_id:
            params["audience_id"] = audience_id
        resend.Contacts.create(params)
        return True
    except Exception:  # noqa: BLE001
        logger.warning("Could not sync newsletter contact to Resend.", exc_info=True)
        return False

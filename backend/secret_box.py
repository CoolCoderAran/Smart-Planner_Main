"""Encryption at rest for calendar credentials (OAuth tokens, Apple app-specific passwords,
private ICS subscription URLs, feed tokens).

    encrypt("secret") -> "v1:gAAAA..."        decrypt("v1:gAAAA...") -> "secret" | None

Keys
  CALENDAR_ENCRYPTION_KEY   one or more Fernet keys, comma separated. The FIRST encrypts; all
                            are tried for decryption, so rotating is: prepend a new key, keep
                            the old one until every row has been re-saved.
                            Generate:  python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
  (unset)                   a key is derived from SECRET_KEY. Fine to start with, but then
                            rotating SECRET_KEY makes stored credentials undecryptable
                            (students just reconnect); set a dedicated key in production.

Plaintext never reaches logs or exceptions from this module: failures return None / raise
messages that contain no secret material.
"""
from __future__ import annotations

import base64
import hashlib
import logging

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

import config

logger = logging.getLogger("syllabix.secret_box")
PREFIX = "v1:"


class KeyNotUsable(RuntimeError):
    """The site's owner has to change CALENDAR_ENCRYPTION_KEY; app.py says so in the log, and to students only that it doesn't work."""


def _fernet() -> MultiFernet:
    keys = []
    for key in config.calendar_encryption_keys():
        try:
            keys.append(Fernet(key.encode()))
        except (ValueError, TypeError):
            raise KeyNotUsable("CALENDAR_ENCRYPTION_KEY contains an invalid Fernet key, so no calendar can be connected. Leave it empty, or put in "
                               "exactly what this prints, without quotes: python -c 'from cryptography.fernet import Fernet; "
                               "print(Fernet.generate_key().decode())'") from None
    if not keys:
        # Legacy key-derivation label from before the Syllabix rename. Never change it:
        # doing so makes every stored calendar credential undecryptable.
        derived = hashlib.sha256(b"smartplanner/calendar-credentials/v1|" + config.secret_key().encode()).digest()
        keys.append(Fernet(base64.urlsafe_b64encode(derived)))
    return MultiFernet(keys)


def check() -> None:
    """Raises KeyNotUsable if nothing could be encrypted: better before somebody logs in to Google than after."""
    _fernet()


def encrypt(plaintext: str | None) -> str | None:
    if plaintext is None:
        return None
    return PREFIX + _fernet().encrypt(plaintext.encode("utf-8")).decode("ascii")


def decrypt(token: str | None) -> str | None:
    """Return the plaintext, or None if it is missing / not decryptable (wrong key, corrupt)."""
    if not token or not token.startswith(PREFIX):
        return None
    try:
        return _fernet().decrypt(token[len(PREFIX):].encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError):
        logger.warning("A stored calendar credential could not be decrypted (key changed?).")
        return None


def digest(value: str) -> str:
    """Stable SHA-256 hex digest, for looking up a secret without storing it in the clear."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()



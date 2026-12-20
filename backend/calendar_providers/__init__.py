"""Calendar providers: one small class per service behind a shared interface (see base.py)."""
from __future__ import annotations

from .base import (Connection, PullResult, Provider, ProviderError, PushResult, RemoteConflict,
                   RemoteEvent, RemoteGone, Window)

PROVIDER_LABELS = {
    "google": "Google Calendar",
    "microsoft": "Microsoft Outlook",
    "apple": "Apple iCloud",
    "ics": ".ics calendar",
}


def get_provider(name: str) -> Provider:
    """Lazy import so a missing optional dependency only affects its own provider."""
    if name == "google":
        from .google import GoogleProvider
        return GoogleProvider()
    if name == "microsoft":
        from .microsoft import MicrosoftProvider
        return MicrosoftProvider()
    if name == "apple":
        from .apple import AppleProvider
        return AppleProvider()
    if name == "ics":
        from .ics import IcsProvider
        return IcsProvider()
    raise ValueError(f"Unknown calendar provider: {name}")



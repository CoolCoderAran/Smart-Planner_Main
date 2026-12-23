"""Calendar providers: one small class per service behind a shared interface (see base.py)."""
from .apple import AppleProvider
from .base import Provider
from .google import GoogleProvider
from .ics import IcsProvider
from .microsoft import MicrosoftProvider

PROVIDER_LABELS = {
    "google": "Google Calendar",
    "microsoft": "Microsoft Outlook",
    "apple": "Apple iCloud",
    "ics": ".ics calendar",
}
_PROVIDERS = {"google": GoogleProvider, "microsoft": MicrosoftProvider, "apple": AppleProvider, "ics": IcsProvider}


def get_provider(name: str) -> Provider:
    return _PROVIDERS[name]()

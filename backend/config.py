"""What the environment says about this deployment. Nothing else in the backend reads environment variables.

Every value is looked up when it is asked for. Spaces around it don't count, and an empty one is the same as none: a line
left blank in ``.env`` means the default. ``.env.example`` explains all of them."""
from __future__ import annotations

import os
from typing import NamedTuple


def _text(name: str, default: str = "") -> str:
    return os.environ.get(name, "").strip() or default


def _list(name: str) -> list[str]:
    return [part.strip() for part in _text(name).split(",") if part.strip()]


def _on(name: str) -> bool:
    return _text(name).lower() in {"1", "true", "yes", "on"}


def _number(name: str, default, least):
    """What can't be read as a number counts as not set."""
    try:
        return max(least, type(default)(_text(name) or default))
    except ValueError:
        return default


# ---------------------------------------------------------------------------
# The site
# ---------------------------------------------------------------------------

def secret_key() -> str:
    """Taken exactly as it stands: with any other key everyone is signed out and stored calendar logins are lost."""
    key = os.environ.get("SECRET_KEY")
    if not key or key.startswith("your_") and is_production():         # an old .env.example had one that everybody can read
        raise RuntimeError("SECRET_KEY must be configured before starting Syllabix. To make one: "
                           "python -c 'import secrets; print(secrets.token_hex(32))'")
    return key


def database_url() -> str:
    url = _text("DATABASE_URL")
    if not url:
        raise RuntimeError("DATABASE_URL is required. Configure a PostgreSQL connection URL; SQLite is not supported.")
    if url.startswith("postgres://"):           # Render and Heroku still hand this out
        url = "postgresql://" + url[len("postgres://"):]
    return url


def db_pool_size() -> int:
    """Connections per process, at most. Each process may open a few more for a moment, to send calendar changes."""
    return _number("DB_POOL_SIZE", 10, 2)


def is_production() -> bool:
    return _text("FLASK_ENV") == "production" or bool(_text("RENDER"))


def app_base_url() -> str:
    """The public address, if the operator has set it."""
    return _text("APP_BASE_URL").rstrip("/")


def base_url() -> str:
    """Where the app is reachable from outside, when the operator or Render says so."""
    return app_base_url() or _text("RENDER_EXTERNAL_URL").rstrip("/")


def demo_enabled() -> bool:
    """The guest demo (demo.py), unless the operator switches it off."""
    return _on("DEMO_MODE") or not _text("DEMO_MODE")


def trusted_proxies() -> int:
    """How many proxies in front of the app can be believed about a visitor's address."""
    return _number("TRUSTED_PROXY_COUNT", 1, 0)


def debug() -> bool:
    """Never on a public server: the debugger runs whatever a visitor types."""
    return _on("FLASK_DEBUG") and not is_production()


def port() -> int:
    return _number("PORT", 5000, 1)


# ---------------------------------------------------------------------------
# AI and the Go sidecar
# ---------------------------------------------------------------------------

def openai_api_key() -> str:
    """Empty without one, and for the placeholder of ``.env.example``."""
    key = _text("OPENAI_API_KEY")
    return "" if key.startswith("sk-proj-your_") else key


def openai_model() -> str:
    return _text("OPENAI_MODEL", "gpt-6-luna")


def assemblyai_api_key() -> str:
    """Empty without one: then Syllabix AI has no microphone (voice.py)."""
    return _text("ASSEMBLYAI_API_KEY")


def ai_timeout_seconds() -> float:
    return _number("AI_REQUEST_TIMEOUT_SECONDS", 25.0, 3.0)


def use_go_engine() -> bool:
    return _on("USE_GO_ENGINE")


def use_go_ai_stream() -> bool:
    return _on("USE_GO_AI_STREAM")


def go_engine_url() -> str:
    return _text("GO_ENGINE_URL", "http://127.0.0.1:8088")


def go_engine_token() -> str:
    return _text("GO_ENGINE_TOKEN")


def go_engine_timeout_ms() -> int:
    return _number("GO_ENGINE_TIMEOUT_MS", 200, 10)


# ---------------------------------------------------------------------------
# Mail
# ---------------------------------------------------------------------------

class SmtpServer(NamedTuple):
    host: str
    port: int
    user: str
    password: str


def smtp_server() -> SmtpServer:
    """Without a host, mail goes out through Resend."""
    return SmtpServer(_text("SMTP_HOST"), _number("SMTP_PORT", 587, 1), _text("SMTP_USER"), _text("SMTP_PASS"))


def mail_sender() -> str:
    return _text("EMAIL_FROM") or _text("RESEND_FROM_EMAIL") or _text("RESEND_FROM")


def resend_api_key() -> str:
    return _text("RESEND_API_KEY")


def resend_audience() -> str:
    return _text("RESEND_AUDIENCE_ID")


# ---------------------------------------------------------------------------
# Google, Microsoft and calendars
# ---------------------------------------------------------------------------

class OAuthClient(NamedTuple):
    """How this site introduces itself to Google or Microsoft."""
    client_id: str
    client_secret: str

    @property
    def configured(self) -> bool:
        return bool(self.client_id and self.client_secret)


def google_client() -> OAuthClient:
    return OAuthClient(_text("GOOGLE_CLIENT_ID"), _text("GOOGLE_CLIENT_SECRET"))


def google_redirect_uri() -> str:
    return _text("GOOGLE_REDIRECT_URI")


def google_signin_redirect_uri() -> str:
    return _text("GOOGLE_SIGNIN_REDIRECT_URI")


def microsoft_client() -> OAuthClient:
    return OAuthClient(_text("MS_CLIENT_ID"), _text("MS_CLIENT_SECRET"))


def microsoft_tenant() -> str:
    return _text("MS_TENANT", "common")


def microsoft_redirect_uri() -> str:
    return _text("MS_REDIRECT_URI")


def apple_caldav_url() -> str:
    return _text("APPLE_CALDAV_BASE_URL", "https://caldav.icloud.com/")


def apple_caldav_hosts() -> list[str]:
    """Servers that may get a student's Apple password besides iCloud's own."""
    return [host.lower() for host in _list("APPLE_CALDAV_ALLOW_HOSTS")]


def calendar_encryption_keys() -> list[str]:
    return _list("CALENDAR_ENCRYPTION_KEY")


# ---------------------------------------------------------------------------
# For the tests. Nothing but "1" switches these on.
# ---------------------------------------------------------------------------

def send_mail_at_once() -> bool:
    return _text("EMAIL_SEND_SYNC") == "1"


def sync_calendars_at_once() -> bool:
    return _text("CALENDAR_SYNC_INLINE") == "1"


def private_hosts_allowed() -> bool:
    """For calendar links. On a server this would open its own network to everyone with an account."""
    return _text("ICS_ALLOW_PRIVATE_HOSTS") == "1"

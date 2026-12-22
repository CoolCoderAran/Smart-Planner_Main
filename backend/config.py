"""What the environment says about this deployment."""
from __future__ import annotations

import os


def is_production() -> bool:
    return os.environ.get("FLASK_ENV") == "production" or bool(os.environ.get("RENDER"))


def base_url() -> str:
    """Where the app is reachable from outside, when the operator or Render says so."""
    return (os.environ.get("APP_BASE_URL", "").strip() or os.environ.get("RENDER_EXTERNAL_URL", "").strip()).rstrip("/")

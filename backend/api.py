"""What the endpoints share: reading a request and answering with an error."""
from flask import jsonify, request

import config


def api_error(message, code, status=400, /, **extra):
    return jsonify({"error": message, "code": code, **extra}), status


def json_body():
    """The JSON object that was sent, {} if there is none or it is malformed (see safe_json)."""
    return request.get_json(silent=True) or {}


def sent_fields():
    """The same for an address that takes an ordinary form as well."""
    return json_body() if request.is_json else request.form


def wants_json():
    """Does a script ask? Otherwise it is a browser that shows a page."""
    return (request.path.startswith("/api/") or request.is_json
            or request.headers.get("X-Requested-With") == "XMLHttpRequest")


def site_url():
    """The address of this site: the public one if it is set, else the one the browser asked for."""
    return config.app_base_url() or request.url_root.rstrip("/")


def truthy(value):
    """A switch as a script, a form or an address sends it."""
    return str(value).strip().lower() in ("true", "1", "on", "yes")


def whole_number(value):
    """An id or a count as it was sent; None if it isn't one."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return None

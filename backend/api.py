"""What the JSON endpoints share: reading a request and answering with an error."""
from flask import jsonify, request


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


def whole_number(value):
    """An id or a count as it was sent; None if it isn't one."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return None

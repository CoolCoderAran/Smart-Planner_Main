"""The address of a static file says what is in it: ``/static/hub.css?v=3f9c01a2b7d4``.

Under such an address a browser may keep the file for a year and doesn't ask again (a page has about twenty of them, and a sound of
Focus Mode is several megabytes). A file that changes gets another address, so everybody has the change with the next page, and
nobody counts versions by hand. Under any other address (without ``v`` as in the web manifest, or with an old one from a page that
is still open) a browser asks every time whether its copy is still right.
"""
import hashlib
import os
from functools import lru_cache

from flask import request
from werkzeug.utils import safe_join

A_YEAR = 365 * 24 * 60 * 60


@lru_cache(maxsize=512)
def _fingerprint(path, _changed, _size):
    with open(path, "rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()[:12]


def version(folder, filename):
    """What the content of this file is called, or None if there is no such file."""
    path = safe_join(str(folder), filename)
    if path is None or not os.path.isfile(path):
        return None
    now = os.stat(path)
    return _fingerprint(path, now.st_mtime_ns, now.st_size)


def register(app):
    @app.url_defaults
    def name_by_content(endpoint, values):
        if endpoint == "static" and "filename" in values:
            values.setdefault("v", version(app.static_folder, values["filename"]))

    def max_age(filename):
        asked = request.args.get("v")
        return A_YEAR if asked and asked == version(app.static_folder, filename) else None
    app.get_send_file_max_age = max_age

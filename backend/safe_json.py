"""Reads the JSON body of a request: what arrives in a view is an object that PostgreSQL can store.

Anything else counts as malformed. ``request.get_json(silent=True)`` then returns None, which every view already
handles; a list, a NaN or ten thousand brackets used to crash them one by one.
"""
from __future__ import annotations

import json
import math
import re

MAX_BYTES = 2 * 1024 * 1024             # parsed, a body can take 30 times its size in memory
MAX_DEPTH = 32
_UNSTORABLE = re.compile("[\0\ud800-\udfff]")      # NUL, and half an emoji (a text that was cut in its middle)


def loads(data):
    try:
        body = json.loads(data)
    except RecursionError:
        raise ValueError("nested too deeply") from None
    if not isinstance(body, dict):
        raise ValueError("not an object")
    return _storable(body)


def _storable(value, depth=0):
    if isinstance(value, str):
        return _UNSTORABLE.sub("", value)
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("NaN and Infinity are not JSON")
    if isinstance(value, (dict, list)) and depth >= MAX_DEPTH:
        raise ValueError("nested too deeply")
    if isinstance(value, dict):
        return {_storable(key): _storable(item, depth + 1) for key, item in value.items()}
    if isinstance(value, list):
        return [_storable(item, depth + 1) for item in value]
    return value

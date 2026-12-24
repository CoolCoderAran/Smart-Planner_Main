"""``/healthz``: can this process do its work? For the host, which restarts it or keeps the last version if it can't."""
import logging
import threading
from time import monotonic

import psycopg
from flask import Blueprint, jsonify

import db
import engine_client

health_bp = Blueprint("health", __name__)
KEEP_SECONDS = 2.0          # anybody can ask, and every answer costs a new connection to the database
_lock = threading.Lock()
_last = (0.0, None)


def _look():
    try:
        db.ping()
        database = "up"
    except psycopg.Error as exc:
        logging.getLogger("syllabix.health").warning("The database doesn't answer: %s", str(exc).strip().split("\n")[0])
        database = "down"
    # Python takes over from an engine that is down, so that is worth knowing but no reason for a restart.
    return {"status": "ok" if database == "up" else "unavailable", "database": database, "engine": engine_client.state()}


@health_bp.route("/healthz")
def healthz():
    global _last
    with _lock:
        until, report = _last
        if monotonic() >= until:
            report = _look()
            _last = (monotonic() + KEEP_SECONDS, report)
    answer = jsonify(report)
    answer.headers["Cache-Control"] = "no-store"
    return answer, 200 if report["status"] == "ok" else 503

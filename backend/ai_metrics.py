"""Structured AI request metrics persisted to ``ai_request_metrics``.

Each row records endpoint, model, status, error code, latency, token usage, MCTS iterations and
reward. ``ai_request_log`` stays the rate-limit ledger (it also feeds the Settings usage
readout); this table is for observability and keeps the latest METRICS_KEEP rows per user.

Inside a request the rows are queued on ``g`` and written by :func:`flush` from a
``teardown_request`` hook, on the request's own connection, after the view has finished. That
means a metric never takes a SECOND pool connection while the request still holds one (with a
small pool, ten slow AI calls would otherwise starve each other), and it can never commit or
roll back the view's unfinished work: by teardown the view is done, and anything it left
uncommitted is rolled back exactly as ``db.close_db`` would. Outside a request (CLI, scripts)
the row is written straight away on its own short-lived connection.
"""
from __future__ import annotations

import logging
import time

from flask import g, has_request_context
from psycopg.pq import TransactionStatus

import db

logger = logging.getLogger("syllabix.ai_metrics")

METRICS_KEEP = 500          # per user, newest first (pruned on write, like sync_history). Milestones stay (milestones.py).

_INSERT = """INSERT INTO ai_request_metrics
                 (user_id, endpoint, model, status, error_code, latency_ms,
                  prompt_tokens, completion_tokens, total_tokens, mcts_iterations, reward_score)
             VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"""


def log_request(user_id, endpoint, status, *, model=None, error_code=None, latency_ms=0,
                usage=None, mcts_iterations=None, reward_score=None):
    usage = usage or {}
    row = (
        user_id, endpoint, model, status, error_code, int(latency_ms or 0),
        usage.get("prompt_tokens"), usage.get("completion_tokens"), usage.get("total_tokens"),
        mcts_iterations, None if reward_score is None else float(reward_score),
    )
    logger.info(
        "ai_request endpoint=%s user=%s status=%s code=%s model=%s latency_ms=%s "
        "tokens=%s iterations=%s reward=%s",
        endpoint, user_id, status, error_code, model, latency_ms,
        usage.get("total_tokens"), mcts_iterations, reward_score,
    )
    if has_request_context():
        g.setdefault("ai_metrics_rows", []).append(row)
        return
    try:
        with db.get_pool().connection() as conn:
            conn.execute(_INSERT, row)
            if user_id is not None:
                _prune(conn, user_id)
    except Exception:  # noqa: BLE001 - metrics must never break the caller
        logger.exception("Failed to write ai_request_metrics row")


def _prune(conn, user_id):
    conn.execute(
        """DELETE FROM ai_request_metrics WHERE user_id = %s AND endpoint NOT LIKE 'milestone:%%' AND id NOT IN
               (SELECT id FROM ai_request_metrics WHERE user_id = %s AND endpoint NOT LIKE 'milestone:%%'
                 ORDER BY id DESC LIMIT %s)""",
        (user_id, user_id, METRICS_KEEP),
    )


def flush(exception=None):
    """teardown_request hook: write this request's queued metrics on its own connection."""
    rows = g.pop("ai_metrics_rows", None)
    if not rows:
        return
    try:
        conn = db.get_db()
        if conn.info.transaction_status != TransactionStatus.IDLE:
            conn.rollback()     # the view is over; close_db would discard this work anyway
        for row in rows:
            conn.execute(_INSERT, row)
        for user_id in {row[0] for row in rows if row[0] is not None}:
            _prune(conn, user_id)
        conn.commit()
    except Exception:  # noqa: BLE001 - metrics must never break a request
        logger.exception("Failed to write ai_request_metrics rows")     # (close_db rolls back)


def init_app(app):
    # teardown_request runs before the app context (and close_db) is torn down, and after a
    # stream_with_context generator has finished.
    app.teardown_request(flush)


class Timer:
    def __init__(self):
        self.started = time.perf_counter()

    @property
    def ms(self):
        return int((time.perf_counter() - self.started) * 1000)

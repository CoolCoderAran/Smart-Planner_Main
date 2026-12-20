"""Structured request metrics persisted to ``ai_request_metrics``.

Each row records endpoint, model, status, error code, latency, token usage, MCTS iterations and
reward. The write uses its OWN pooled connection, so it can never commit or roll back the
calling request's unfinished work, and a logging failure never breaks the request.
"""
from __future__ import annotations

import logging
import time

import db

logger = logging.getLogger("syllabix.ai_metrics")


def log_request(user_id, endpoint, status, *, model=None, error_code=None, latency_ms=0,
                usage=None, mcts_iterations=None, reward_score=None):
    usage = usage or {}
    try:
        with db.get_pool().connection() as conn:
            conn.execute(
                """INSERT INTO ai_request_metrics
                       (user_id, endpoint, model, status, error_code, latency_ms,
                        prompt_tokens, completion_tokens, total_tokens,
                        mcts_iterations, reward_score)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (
                    user_id, endpoint, model, status, error_code, int(latency_ms or 0),
                    usage.get("prompt_tokens"), usage.get("completion_tokens"),
                    usage.get("total_tokens"), mcts_iterations,
                    None if reward_score is None else float(reward_score),
                ),
            )
    except Exception:  # noqa: BLE001 - metrics must never break a request
        logger.exception("Failed to write ai_request_metrics row")
    logger.info(
        "ai_request endpoint=%s user=%s status=%s code=%s model=%s latency_ms=%s "
        "tokens=%s iterations=%s reward=%s",
        endpoint, user_id, status, error_code, model, latency_ms,
        usage.get("total_tokens"), mcts_iterations, reward_score,
    )


class Timer:
    def __init__(self):
        self.started = time.perf_counter()

    @property
    def ms(self):
        return int((time.perf_counter() - self.started) * 1000)

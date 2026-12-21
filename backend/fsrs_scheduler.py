"""FSRS spaced-repetition review engine (Cognitive Engine v3).

Pure-Python FSRS-4.5 (Free Spaced Repetition Scheduler, open-spaced-repetition) with its published
default weights. Memory state per exam / quiz / memorization unit (a planner task):

* **stability** S (days): the interval after which retrievability falls to 90%,
* **difficulty** D in [1, 10],
* **retrievability** R(t) = (1 + FACTOR * t / S) ** DECAY, with DECAY = -0.5 and FACTOR = 19/81
  so that R(S) = 0.9.

Ratings: 1 Again, 2 Hard, 3 Good, 4 Easy.

* first review:  S0 = w[G-1];  D0(G) = w4 - (G - 3) * w5
* difficulty:    D' = w7 * D0(3) + (1 - w7) * (D - w6 * (G - 3))       (mean reversion)
* success G>=2:  S' = S * (1 + e^w8 * (11 - D) * S^-w9 * (e^(w10 (1 - R)) - 1) * hard * easy)
                 hard = w15 if G == 2, easy = w16 if G == 4
* lapse G=1:     S' = min(S, w11 * D^-w12 * ((S + 1)^w13 - 1) * e^(w14 (1 - R)))
* next interval for desired retention r:  I = S / FACTOR * (r^(1/DECAY) - 1)   (= S when r = 0.9)

Scheduling: a unit is due once R would drop below its ``desired_retention`` (default 0.9). Due
reviews become short MCTS tasks (see :func:`review_specs`) with a release time just before the
due moment and a deadline at it, so the optimizer places each review *right before* retention
drops, never weeks early. Before an exam date the last review is pulled in ahead of the exam.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

W = (0.4872, 1.4003, 3.7145, 13.8206, 5.1618, 1.2298, 0.8975, 0.031, 1.6474, 0.1367, 1.0461,
     2.1072, 0.0793, 0.3246, 1.587, 0.2272, 2.8755)
DECAY = -0.5
FACTOR = 19.0 / 81.0
RATINGS = {"again": 1, "hard": 2, "good": 3, "easy": 4}
RATING_NAMES = {v: k for k, v in RATINGS.items()}
MIN_STABILITY = 0.1
MAX_INTERVAL_DAYS = 365.0
DEFAULT_RETENTION = 0.9
REVIEW_ID_BASE = -1_000_000          # synthetic MCTS ids: REVIEW_ID_BASE - fsrs_states.id
MEMORY_HINT = ("exam", "quiz", "midterm", "final", "test", "memorize", "memorise", "flashcard", "vocab")


@dataclass(frozen=True)
class MemoryState:
    stability: Optional[float] = None       # None = never reviewed
    difficulty: Optional[float] = None
    last_review: Optional[datetime] = None
    reps: int = 0
    lapses: int = 0


def _clamp(x, lo, hi):
    return lo if x < lo else hi if x > hi else x


def parse_rating(value):
    if isinstance(value, str) and value.strip().lower() in RATINGS:
        return RATINGS[value.strip().lower()]
    try:
        value = int(value)
    except (TypeError, ValueError):
        return None
    return value if 1 <= value <= 4 else None


def init_difficulty(rating):
    return _clamp(W[4] - (rating - 3) * W[5], 1.0, 10.0)


def retrievability(elapsed_days, stability):
    if stability is None or stability <= 0:
        return 0.0
    return (1.0 + FACTOR * max(0.0, elapsed_days) / stability) ** DECAY


def interval_days(stability, desired_retention=DEFAULT_RETENTION):
    r = _clamp(desired_retention, 0.7, 0.99)
    return _clamp(stability / FACTOR * (r ** (1.0 / DECAY) - 1.0), 0.0, MAX_INTERVAL_DAYS)


def _next_difficulty(d, rating):
    return _clamp(W[7] * init_difficulty(3) + (1 - W[7]) * (d - W[6] * (rating - 3)), 1.0, 10.0)


def _success_stability(d, s, r, rating):
    hard = W[15] if rating == 2 else 1.0
    easy = W[16] if rating == 4 else 1.0
    return s * (1.0 + math.exp(W[8]) * (11.0 - d) * s ** -W[9] * (math.exp(W[10] * (1.0 - r)) - 1.0) * hard * easy)


def _lapse_stability(d, s, r):
    return min(s, W[11] * d ** -W[12] * ((s + 1.0) ** W[13] - 1.0) * math.exp(W[14] * (1.0 - r)))


def review(state: MemoryState, rating, now: datetime, desired_retention=DEFAULT_RETENTION):
    """Apply one review. Returns ``(new_state, retrievability_before, interval_days, next_review_at)``."""
    rating = parse_rating(rating)
    if rating is None:
        raise ValueError("rating must be again, hard, good or easy (1-4)")
    if state.stability is None or state.last_review is None:
        s, d, r = W[rating - 1], init_difficulty(rating), 1.0
    else:
        elapsed = (now - state.last_review).total_seconds() / 86400.0
        r = retrievability(elapsed, state.stability)
        d = _next_difficulty(state.difficulty or init_difficulty(3), rating)
        s = _success_stability(d, state.stability, r, rating) if rating > 1 else _lapse_stability(d, state.stability, r)
    s = _clamp(s, MIN_STABILITY, 36500.0)
    days = interval_days(s, desired_retention)
    if rating == 1:
        days = max(days, 10.0 / 1440.0)          # Again: see it again soon (FSRS relearning)
    new = MemoryState(round(s, 4), round(d, 4), now, state.reps + 1, state.lapses + (1 if rating == 1 and state.reps else 0))
    return new, round(r, 4), round(days, 4), now + timedelta(days=days)


def interval_label(days):
    """'10 min', '12 h', '4 days' for the rating bar and messages."""
    if days < 1 / 24:
        return f"{max(1, round(days * 1440))} min"
    if days < 1:
        return f"{round(days * 24)} h"
    n = round(days)
    return f"{n} day{'s' if n != 1 else ''}"


def preview_intervals(state: MemoryState, now: datetime, desired_retention=DEFAULT_RETENTION):
    """What each rating would schedule, without saving: {'again': {'days', 'label'}, ...}."""
    out = {}
    for name in ("again", "hard", "good", "easy"):
        _new, _r, days, _at = review(state, name, now, desired_retention)
        out[name] = {"days": days, "label": interval_label(days)}
    return out


def due_at(state: MemoryState, desired_retention=DEFAULT_RETENTION):
    if state.stability is None or state.last_review is None:
        return None
    return state.last_review + timedelta(days=interval_days(state.stability, desired_retention))


def looks_like_memory_unit(title, subject=""):
    text = f"{title} {subject}".lower()
    return any(word in text for word in MEMORY_HINT)


def review_minutes(difficulty, new=False):
    if new or difficulty is None:
        return 30
    return int(_clamp(15 + round(2 * (difficulty - 1)), 15, 35))


# ---------------------------------------------------------------------------
# PostgreSQL
# ---------------------------------------------------------------------------

def _aware(value):
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _state(row):
    return MemoryState(row["stability"], row["difficulty"], _aware(row["last_reviewed_at"]), row["reps"] or 0, row["lapses"] or 0)


def state_to_dict(row, now=None):
    now = now or datetime.now(timezone.utc)
    st = _state(row)
    live_r = None
    if st.stability and st.last_review:
        live_r = round(retrievability((now - st.last_review).total_seconds() / 86400.0, st.stability), 4)
    nxt = _aware(row["next_review_at"])
    return {
        "id": row["id"], "task_id": row["task_id"], "title": row.get("title"),
        "stability_days": st.stability, "difficulty": st.difficulty, "retrievability": live_r,
        "desired_retention": row["desired_retention"], "reps": st.reps, "lapses": st.lapses,
        "last_rating": RATING_NAMES.get(row["last_rating"]),
        "last_reviewed_at": st.last_review.isoformat() if st.last_review else None,
        "next_review_at": nxt.isoformat() if nxt else None,
        "due": bool(nxt and nxt <= now),
    }


_COLS = """s.id, s.task_id, s.stability, s.difficulty, s.retrievability, s.last_reviewed_at, s.next_review_at,
           s.desired_retention, s.reps, s.lapses, s.last_rating, t.title, t.subject, t.priority, t.due_date,
           t.due_time, t.completed"""


def get_state(conn, user_id, task_id):
    return conn.execute(
        f"SELECT {_COLS} FROM fsrs_states s JOIN planner_tasks t ON t.id = s.task_id "
        "WHERE s.user_id = %s AND s.task_id = %s AND t.is_deleted = 0",
        (user_id, task_id),
    ).fetchone()


def list_states(conn, user_id):
    return conn.execute(
        f"SELECT {_COLS} FROM fsrs_states s JOIN planner_tasks t ON t.id = s.task_id "
        "WHERE s.user_id = %s AND t.is_deleted = 0 ORDER BY s.next_review_at NULLS FIRST, s.id",
        (user_id,),
    ).fetchall()


def enable_unit(conn, user_id, task_id, desired_retention=DEFAULT_RETENTION, now=None):
    """Track a task as a memory unit (idempotent). A new unit is due for its first review now."""
    now = now or datetime.now(timezone.utc)
    conn.execute(
        """INSERT INTO fsrs_states (user_id, task_id, desired_retention, next_review_at)
           VALUES (%s, %s, %s, %s)
           ON CONFLICT (task_id) DO UPDATE SET desired_retention = EXCLUDED.desired_retention, updated_at = now()""",
        (user_id, task_id, _clamp(float(desired_retention), 0.7, 0.99), now),
    )
    return get_state(conn, user_id, task_id)


def disable_unit(conn, user_id, task_id):
    return conn.execute("DELETE FROM fsrs_states WHERE user_id = %s AND task_id = %s", (user_id, task_id)).rowcount


def record_review(conn, user_id, task_id, rating, now=None):
    """Apply a rating (creating the unit if needed). Returns the updated row dict."""
    now = now or datetime.now(timezone.utc)
    row = get_state(conn, user_id, task_id) or enable_unit(conn, user_id, task_id, now=now)
    new, r_before, days, next_at = review(_state(row), rating, now, row["desired_retention"])
    conn.execute(
        """UPDATE fsrs_states SET stability = %s, difficulty = %s, retrievability = %s, last_reviewed_at = %s,
                  next_review_at = %s, reps = %s, lapses = %s, last_rating = %s, updated_at = now()
            WHERE id = %s""",
        (new.stability, new.difficulty, r_before, now, next_at, new.reps, new.lapses, parse_rating(rating), row["id"]),
    )
    out = state_to_dict(get_state(conn, user_id, task_id), now)
    out.update(interval_days=days, retrievability_at_review=r_before)
    return out


def review_specs(conn, user_id, cfg, task_deadline):
    """MCTS TaskSpecs for reviews that come due within the horizon.

    Returns ``(specs, mapping)``: ``mapping[synthetic_id] = {"task_id", "title", "kind": "review"}``.
    Window: release = due - max(12 h, 25% of the interval), deadline = due. Overdue reviews are
    due within the next day. An exam date before the due moment pulls the review in ahead of it.
    """
    from mcts_scheduler import TaskSpec

    now = cfg.now.astimezone(timezone.utc)
    horizon_end = now + timedelta(days=cfg.horizon_days)
    specs, mapping = [], {}
    for row in list_states(conn, user_id):
        if row["completed"]:
            continue
        exam = task_deadline(row["due_date"], row["due_time"], cfg.tz) if row["due_date"] else None
        if exam is not None and exam <= now:
            continue                         # the exam is over: stop reviewing
        due = _aware(row["next_review_at"]) or now
        st = _state(row)
        if exam is not None and due > exam:
            due = exam - timedelta(hours=2)
        if due > horizon_end:
            continue
        if due <= now:
            release, deadline = now, now + timedelta(days=1)
        else:
            window = timedelta(days=max(0.5, 0.25 * interval_days(st.stability, row["desired_retention"]))) \
                if st.stability else timedelta(hours=12)
            release, deadline = max(now, due - window), due
        sid = REVIEW_ID_BASE - row["id"]
        specs.append(TaskSpec(
            id=sid, title=f"Review: {row['title']}", remaining_minutes=review_minutes(st.difficulty, st.stability is None),
            deadline=deadline.astimezone(cfg.tz), priority=int(row["priority"] or 2), difficulty=2,
            course=row["subject"] or "", release=release.astimezone(cfg.tz),
        ))
        mapping[sid] = {"task_id": row["task_id"], "title": row["title"], "kind": "review"}
    return specs, mapping


def remap_review_ids(payload, mapping):
    """Replace synthetic review ids in an optimizer payload with the real task ids (in place)."""
    if not mapping:
        return payload
    for opt in payload.get("options", []):
        for b in opt.get("blocks", []):
            m = mapping.get(b.get("task_id"))
            if m:
                b.update(task_id=m["task_id"], kind="review", title=f"Review: {m['title']}")
        for u in opt.get("unscheduled", []):
            m = mapping.get(u.get("task_id"))
            if m:
                u.update(task_id=m["task_id"], kind="review")
    for t in (payload.get("symbolic") or {}).get("trace", []):
        m = mapping.get(t.get("task_id"))
        if m:
            t["task_id"] = m["task_id"]
    return payload

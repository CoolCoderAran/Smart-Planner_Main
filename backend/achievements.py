import logging
from collections import Counter, defaultdict
from datetime import datetime, timezone

import db
import streaks
from timezones import count, minutes_of_day, to_local, user_zone


def unlock(conn, user_id, achievement_ids):
    """Grant achievements idempotently using PostgreSQL ON CONFLICT."""
    conn.execute(
        """INSERT INTO user_achievements (user_id, achievement_id, earned_at)
           SELECT %s, id, %s FROM unnest(%s::text[]) AS id
           ON CONFLICT (user_id, achievement_id) DO NOTHING""",
        (user_id, datetime.now(timezone.utc).replace(tzinfo=None), achievement_ids),
    )


REVIEWS = """SELECT COALESCE(SUM(s.reps), 0) AS n FROM fsrs_states s JOIN planner_tasks t ON t.id = s.task_id
              WHERE s.user_id = %s AND NOT t.is_sample"""


def reset(conn, user_id):
    """Takes all badges away. From now on only what happens after this moment counts. Returns how many of those on the page went."""
    gone = [row["achievement_id"] for row in conn.execute(
        "DELETE FROM user_achievements WHERE user_id = %s RETURNING achievement_id", (user_id,)).fetchall()]
    conn.execute(f"UPDATE users SET badges_since = %s, badges_reviews_before = ({REVIEWS}) WHERE id = %s",
                 (datetime.now(timezone.utc).replace(tzinfo=None), user_id, user_id))
    return len(set(gone) & set(MASTERY_IDS))


def _starts(conn, user_id):
    """``(the moment badges are counted from, reviews done before it)``: when the student has reset them, else the beginning."""
    row = conn.execute("SELECT badges_since, badges_reviews_before FROM users WHERE id = %s", (user_id,)).fetchone()
    return (row["badges_since"] or datetime(1970, 1, 1), row["badges_reviews_before"]) if row else (datetime(1970, 1, 1), 0)


def _collect_stats(conn, user_id, tz):
    """Gather every metric the achievement rules need with a handful of queries."""
    since, _reviews = _starts(conn, user_id)
    # Sample-week rows (Cycle 4 onboarding) must never earn permanent badges.
    sessions = conn.execute(
        """SELECT completed_at, duration_minutes, mode
             FROM focus_sessions
            WHERE user_id = %s AND status = 'completed' AND NOT is_sample AND completed_at >= %s""",
        (user_id, since),
    ).fetchall()

    modes = Counter()
    minutes_by_day = defaultdict(int)
    sessions_by_day = Counter()
    early = night = total_minutes = 0
    study_dates = []

    for row in sessions:
        minutes = row["duration_minutes"] or 0
        total_minutes += minutes
        modes[row["mode"] or "pomodoro"] += 1

        local = to_local(row["completed_at"], tz)
        day = local.date()
        study_dates.append(day)
        minutes_by_day[day] += minutes
        sessions_by_day[day] += 1
        if local.hour < 8:
            early += 1
        if local.hour >= 22:
            night += 1

    today = datetime.now(tz).date()
    streak = streaks.streaks_from_dates(study_dates, today)

    task_count = conn.execute(
        """SELECT COUNT(*) AS value FROM planner_tasks
            WHERE user_id = %s AND is_deleted = 0 AND parent_id IS NULL AND NOT is_sample AND created_at >= %s""",
        (user_id, since),
    ).fetchone()["value"]

    created = conn.execute(
        "SELECT created_at FROM users WHERE id = %s", (user_id,)
    ).fetchone()
    account_age_days = 0
    created_local = to_local(max(created["created_at"], since), tz) if created else None
    if created_local is not None:
        account_age_days = (today - created_local.date()).days

    return {
        "sessions": len(sessions),
        "minutes": total_minutes,
        "streak": streak["current_streak"],
        "tasks": task_count,
        "early": early,
        "night": night,
        "dailyminutes": max(minutes_by_day.values(), default=0),
        "dailysessions": max(sessions_by_day.values(), default=0),
        "account_age": account_age_days,
        "pomodoro": modes["pomodoro"],
        "deepwork": modes["deepwork"],
        "quickburst": modes["quickburst"],
        "examcrunch": modes["examcrunch"],
    }


def check_achievements(user_id):
    """Evaluate every achievement rule for user_id and unlock earned badges."""
    conn = db.get_db()
    try:
        definitions = conn.execute(
            "SELECT id, requirement_type, requirement_value FROM achievements"
        ).fetchall()
        tz = user_zone(conn, user_id)
        stats = _collect_stats(conn, user_id, tz)

        unlock(conn, user_id, [row["id"] for row in definitions
                               if stats.get(row["requirement_type"], -1) >= row["requirement_value"]])
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    try:
        check_mastery(conn, user_id, collect_mastery_stats(conn, user_id, tz))
        conn.commit()
    except Exception:  # noqa: BLE001 - Mastery badges are additive; never fail the caller's action
        conn.rollback()
        logging.getLogger("syllabix.achievements").warning("Mastery evaluation failed", exc_info=True)


def get_user_achievements(user_id):
    """Return all achievement definitions with unlocked status and timestamp."""
    rows = db.get_db().execute(
        """SELECT a.id, a.title, a.description, a.icon, ua.earned_at
             FROM achievements a
             LEFT JOIN user_achievements ua
                    ON a.id = ua.achievement_id AND ua.user_id = %s
            WHERE left(a.id, 8) <> 'mastery_'
            ORDER BY (ua.earned_at IS NULL) ASC, ua.earned_at DESC, a.id ASC""",
        (user_id,),
    ).fetchall()

    return [
        {
            "id": row["id"],
            "name": row["title"],
            "desc": row["description"],
            "icon": row["icon"],
            "earned_at": row["earned_at"].isoformat() if row["earned_at"] else None,
            "unlocked": row["earned_at"] is not None,
        }
        for row in rows
    ]


# ---------------------------------------------------------------------------
# Mastery badges: tiered, meaningful, backed by real telemetry (migration 0005)
# ---------------------------------------------------------------------------

CATEGORIES = (
    ("consistency", "Consistency"),
    ("focus", "Focus & Flow"),
    ("neuro", "Neuro-Symbolic Mastery"),
)

# (id, title, category, track, tier, icon, metric, target, unit, description)
MASTERY = (
    ("mastery_first_flame", "First Flame", "consistency", "streak", 1, "flame", "best_streak", 3, "days",
     "Study 3 days in a row (grace days keep a streak alive)."),
    ("mastery_steady_rhythm", "Steady Rhythm", "consistency", "streak", 2, "activity", "best_streak", 7, "days",
     "A 7-day study streak."),
    ("mastery_unstoppable", "Unstoppable", "consistency", "streak", 3, "zap", "best_streak", 30, "days",
     "A 30-day study streak."),
    ("mastery_deep_diver", "Deep Diver", "focus", "deep", 1, "timer", "longest_session", 60, "min",
     "One focus session of 60 minutes or more."),
    ("mastery_early_bird", "Early Bird", "focus", "early", 1, "sunrise", "early_sessions", 3, "sessions",
     "3 focus sessions started before 8 AM."),
    ("mastery_night_owl", "Night Owl", "focus", "night", 1, "moon", "night_sessions", 3, "sessions",
     "3 focus sessions started after 10 PM."),
    ("mastery_peak_performer", "Peak Performer", "focus", "peak", 1, "target", "peak_sessions", 5, "sessions",
     "5 focus sessions inside your peak focus window."),
    ("mastery_flow_master", "Flow Master", "focus", "flow", 1, "heart-pulse", "flow_sessions", 1, "session",
     "A 25+ minute session with zero pauses."),
    ("mastery_rule_architect", "Rule Architect", "neuro", "rules", 1, "wand-sparkles", "rules_created", 1, "rule",
     "Write your own Lisp scheduling rule."),
    ("mastery_rescue_pilot", "Rescue Pilot", "neuro", "rescue", 1, "refresh-cw", "rescues_applied", 1, "rescue",
     "Recover a crowded week with Rescue My Week."),
    ("mastery_calibrated_mind", "Calibrated Mind", "neuro", "calibrated", 1, "gauge", "calibrated_sessions", 5, "sessions",
     "5 sessions within 10% of Syllabix's calibrated estimate."),
    ("mastery_memory_keeper", "Memory Keeper", "neuro", "memory", 1, "brain", "reviews_done", 10, "reviews",
     "Complete 10 FSRS memory reviews."),
)
MASTERY_IDS = tuple(m[0] for m in MASTERY)
FLOW_MIN_MINUTES = 25
CALIBRATED_TOLERANCE = 0.10
_catalog_synced = False


def hint_for(metric, current, target, peak_label=None):
    """How to earn a locked badge, in plain words."""
    left = max(0, target - current)
    if metric == "best_streak":
        return f"{count(left, 'more study day')} in a row"
    if metric == "longest_session":
        return f"Stay with one session for {target} minutes" + (f" (your longest is {current})" if current else "")
    if metric == "early_sessions":
        return f"{count(left, 'more session')} started before 8 AM"
    if metric == "night_sessions":
        return f"{count(left, 'more session')} started after 10 PM"
    if metric == "peak_sessions":
        return f"{count(left, 'more session')} in your peak window" + (f" ({peak_label})" if peak_label else "")
    if metric == "flow_sessions":
        return f"One {FLOW_MIN_MINUTES}+ minute session without pausing"
    if metric == "rules_created":
        return "Type /rule in the Planner to write one"
    if metric == "rescues_applied":
        return "Run Rescue My Week when a week gets crowded"
    if metric == "calibrated_sessions":
        return f"{count(left, 'more session')} within 10% of the calibrated time"
    return count(left, "more memory review")          # reviews_done


def evaluate(stats, earned=None, unseen=(), peak_label=None):
    """Pure: badge list + summary from metric values. ``earned``: id -> earned_at (persisted
    unlocks never go away, even if a streak later breaks)."""
    earned = earned or {}
    badges = []
    for order, (bid, title, cat, track, tier, icon, metric, target, unit, desc) in enumerate(MASTERY):
        value = int(stats.get(metric) or 0)
        unlocked = bid in earned or value >= target
        current = target if unlocked else min(value, target)
        badges.append({
            "id": bid, "name": title, "category": cat, "track": track, "tier": tier, "icon": icon, "desc": desc,
            "metric": metric, "target": target, "current": current, "unit": unit,
            "progress": round(current / target, 3), "unlocked": unlocked,
            "earned_at": earned[bid].isoformat() if earned.get(bid) is not None and hasattr(earned[bid], "isoformat") else None,
            "new": bid in unseen, "order": order,
            "progress_label": f"{current} / {target} {unit}",
            "hint": None if unlocked else hint_for(metric, value, target, peak_label),
        })
    locked = [b for b in badges if not b["unlocked"]]
    # A tier only counts as "next" once the tier below it is unlocked.
    open_tiers = [b for b in locked if all(o["unlocked"] for o in badges if o["track"] == b["track"] and o["tier"] < b["tier"])]
    nxt = max(open_tiers, key=lambda b: (b["progress"], -(b["target"] - b["current"]), -b["order"]), default=None)
    return {
        "badges": badges,
        "categories": [{"key": k, "label": label, "unlocked": sum(1 for b in badges if b["category"] == k and b["unlocked"]),
                        "total": sum(1 for b in badges if b["category"] == k)} for k, label in CATEGORIES],
        "unlocked": sum(1 for b in badges if b["unlocked"]), "total": len(badges),
        "next": nxt, "new": [b for b in badges if b["new"]],
    }


def sync_catalog(conn):
    """Upsert the Mastery definitions (needs migration 0005). The caller's transaction may still be
    rolled back, so they only count as stored when a later request finds them there."""
    global _catalog_synced
    if _catalog_synced:
        return
    definitions = [(bid, title, desc, icon, metric, target, cat, track, tier, i)
                   for i, (bid, title, cat, track, tier, icon, metric, target, _unit, desc) in enumerate(MASTERY)]
    stored = conn.execute(
        """SELECT id, title, description, icon, requirement_type, requirement_value, category, track, tier, sort_order
             FROM achievements WHERE id = ANY(%s) ORDER BY sort_order""", (list(MASTERY_IDS),)).fetchall()
    if [tuple(row.values()) for row in stored] == definitions:
        _catalog_synced = True
        return
    with conn.cursor() as cur:
        cur.executemany(
            """INSERT INTO achievements (id, title, description, icon, requirement_type, requirement_value,
                                         category, track, tier, sort_order)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT (id) DO UPDATE SET title = EXCLUDED.title, description = EXCLUDED.description,
                   icon = EXCLUDED.icon, requirement_type = EXCLUDED.requirement_type,
                   requirement_value = EXCLUDED.requirement_value, category = EXCLUDED.category,
                   track = EXCLUDED.track, tier = EXCLUDED.tier, sort_order = EXCLUDED.sort_order""",
            definitions,
        )


def collect_mastery_stats(conn, user_id, tz):
    """Metric values from PostgreSQL (sample-week rows never count)."""
    import analytics_engine
    import scheduling_data
    now = datetime.now(tz)
    prefs = scheduling_data.get_prefs(conn, user_id)
    peak_s, peak_e = minutes_of_day(prefs["peak_start"]), minutes_of_day(prefs["peak_end"])
    since, reviews_before = _starts(conn, user_id)
    rows = conn.execute(
        """SELECT started_at, completed_at, duration_minutes, pause_count, total_paused_seconds, calibrated_minutes
             FROM focus_sessions
            WHERE user_id = %s AND status = 'completed' AND NOT is_sample AND completed_at >= %s""",
        (user_id, since),
    ).fetchall()
    stats = {"best_streak": 0, "longest_session": 0, "early_sessions": 0, "night_sessions": 0, "peak_sessions": 0,
             "flow_sessions": 0, "calibrated_sessions": 0}
    days = []
    for r in rows:
        minutes = int(r["duration_minutes"] or 0)
        ended = to_local(r["completed_at"], tz)
        started = to_local(r["started_at"], tz) or ended
        if minutes > 0:
            days.append(ended.date())
        stats["longest_session"] = max(stats["longest_session"], minutes)
        h = started.hour
        m = h * 60 + started.minute
        stats["early_sessions"] += 4 <= h < 8
        stats["night_sessions"] += h >= 22 or h < 4
        stats["peak_sessions"] += peak_s <= m < peak_e
        stats["flow_sessions"] += minutes >= FLOW_MIN_MINUTES and not (r["pause_count"] or 0) and not (r["total_paused_seconds"] or 0)
        cal = r["calibrated_minutes"]
        stats["calibrated_sessions"] += bool(cal) and abs(minutes - cal) <= CALIBRATED_TOLERANCE * cal
    stats["best_streak"] = analytics_engine.grace_streak(days, now.date())["best"]
    one = lambda sql, *more: conn.execute(sql, (user_id, *more)).fetchone()["n"] or 0  # noqa: E731
    from_then = since.replace(tzinfo=timezone.utc)
    stats["rules_created"] = one("SELECT COUNT(*) AS n FROM symbolic_rules WHERE user_id = %s AND NOT is_sample AND created_at >= %s", from_then)
    stats["rescues_applied"] = one("SELECT COUNT(*) AS n FROM rescue_proposals WHERE user_id = %s AND consumed_at >= %s", from_then)
    stats["reviews_done"] = max(0, one(REVIEWS) - reviews_before)
    stats["peak_label"] = f"{prefs['peak_start']}–{prefs['peak_end']}"
    return stats


def check_mastery(conn, user_id, stats):
    """Unlock every Mastery badge the student has earned. Returns the newly unlocked ids.
    The caller commits."""
    sync_catalog(conn)
    earned = {r["achievement_id"] for r in conn.execute(
        "SELECT achievement_id FROM user_achievements WHERE user_id = %s AND achievement_id = ANY(%s)",
        (user_id, list(MASTERY_IDS)),
    ).fetchall()}
    new = []
    for bid, *_rest in MASTERY:
        metric, target = _rest[5], _rest[6]
        if bid not in earned and int(stats.get(metric) or 0) >= target:
            new.append(bid)
    if new:
        unlock(conn, user_id, new)
    return new


def mastery_payload(conn, user_id):
    """Evaluate (unlocking anything newly earned) and return the badge list for the UI."""
    stats = collect_mastery_stats(conn, user_id, user_zone(conn, user_id))
    check_mastery(conn, user_id, stats)
    rows = conn.execute(
        """SELECT achievement_id, earned_at, seen_at FROM user_achievements
            WHERE user_id = %s AND achievement_id = ANY(%s)""",
        (user_id, list(MASTERY_IDS)),
    ).fetchall()
    earned = {r["achievement_id"]: r["earned_at"] for r in rows}
    unseen = {r["achievement_id"] for r in rows if r["seen_at"] is None}
    classic = conn.execute(
        "SELECT COUNT(*) AS n FROM user_achievements WHERE user_id = %s AND NOT (achievement_id = ANY(%s))",
        (user_id, list(MASTERY_IDS)),
    ).fetchone()["n"]
    out = evaluate(stats, earned, unseen, stats.get("peak_label"))
    out["classic_unlocked"] = classic
    out["stats"] = {k: v for k, v in stats.items() if k != "peak_label"}
    return out


def mark_seen(conn, user_id, ids):
    ids = [i for i in ids if i in MASTERY_IDS]
    if not ids:
        return 0
    return conn.execute(
        "UPDATE user_achievements SET seen_at = %s WHERE user_id = %s AND achievement_id = ANY(%s) AND seen_at IS NULL",
        (datetime.now(timezone.utc).replace(tzinfo=None), user_id, ids),
    ).rowcount


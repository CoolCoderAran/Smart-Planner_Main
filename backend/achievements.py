"""The badges on Analytics: twelve, each for something that helps, counted from what a student really did (migration 0005).

As long as a sample semester is there, it counts here like on every other page. But only what a student did themselves is written
down, so the rest goes when the sample does.
"""
from datetime import datetime, timezone

import db
import streaks
from timezones import clock_at, count, minutes_of_day, to_local, user_zone


def unlock(conn, user_id, achievement_ids):
    """Grant achievements idempotently using PostgreSQL ON CONFLICT."""
    conn.execute(
        """INSERT INTO user_achievements (user_id, achievement_id, earned_at)
           SELECT %s, id, %s FROM unnest(%s::text[]) AS id
           ON CONFLICT (user_id, achievement_id) DO NOTHING""",
        (user_id, datetime.now(timezone.utc).replace(tzinfo=None), achievement_ids),
    )


REVIEWS = """SELECT COALESCE(SUM(s.reps), 0) AS n FROM fsrs_states s JOIN planner_tasks t ON t.id = s.task_id
              WHERE s.user_id = %s AND t.is_sample = %s"""


THE_BEGINNING = datetime(1970, 1, 1)


def reset(conn, user_id):
    """Takes all badges away. From now on only what happens after this moment counts. Returns how many there were."""
    there_were = mastery_payload(conn, user_id)["unlocked"]
    conn.execute("DELETE FROM user_achievements WHERE user_id = %s", (user_id,))
    conn.execute(f"UPDATE users SET badges_since = %s, badges_reviews_before = ({REVIEWS}) WHERE id = %s",
                 (datetime.now(timezone.utc).replace(tzinfo=None), user_id, False, user_id))
    return there_were


def _starts(conn, user_id):
    """``(the moment badges are counted from, reviews done before it)``: when the student has reset them, else the beginning."""
    row = conn.execute("SELECT badges_since, badges_reviews_before FROM users WHERE id = %s", (user_id,)).fetchone()
    return (row["badges_since"] or THE_BEGINNING, row["badges_reviews_before"]) if row else (THE_BEGINNING, 0)


def check_achievements(user_id):
    """Write down what the student has earned by now."""
    conn = db.get_db()
    try:
        check_mastery(conn, user_id, collect_mastery_stats(conn, user_id, user_zone(conn, user_id)))
        conn.commit()
    except Exception:
        conn.rollback()
        raise


CATEGORIES = (
    ("consistency", "Consistency"),
    ("focus", "Focus & flow"),
    ("neuro", "Smart planning"),
)

# (id, title, category, track, tier, icon, metric, target, unit, description)
MASTERY = (
    ("mastery_first_flame", "First Flame", "consistency", "streak", 1, "flame", "best_streak", 3, "days",
     "Study 3 days in a row. One missed day a week is forgiven."),
    ("mastery_steady_rhythm", "Steady Rhythm", "consistency", "streak", 2, "activity", "best_streak", 7, "days",
     "A 7-day study streak."),
    ("mastery_unstoppable", "Unstoppable", "consistency", "streak", 3, "zap", "best_streak", 30, "days",
     "A 30-day study streak."),
    ("mastery_deep_diver", "Deep Diver", "focus", "deep", 1, "timer", "longest_session", 60, "min",
     "One focus session of 60 minutes or more."),
    ("mastery_early_bird", "Early Bird", "focus", "early", 1, "sunrise", "early_sessions", 3, "sessions",
     "3 focus sessions started before 8 in the morning."),
    ("mastery_night_owl", "Night Owl", "focus", "night", 1, "moon", "night_sessions", 3, "sessions",
     "3 focus sessions started after 10 at night."),
    ("mastery_peak_performer", "Peak Performer", "focus", "peak", 1, "target", "peak_sessions", 5, "sessions",
     "5 focus sessions in the peak hours of your scheduling preferences."),
    ("mastery_flow_master", "Flow Master", "focus", "flow", 1, "heart-pulse", "flow_sessions", 1, "session",
     "A 25+ minute session with zero pauses."),
    ("mastery_rule_architect", "Rule Architect", "neuro", "rules", 1, "wand-sparkles", "rules_created", 1, "rule",
     "Give Syllabix a scheduling rule of your own."),
    ("mastery_rescue_pilot", "Rescue Pilot", "neuro", "rescue", 1, "refresh-cw", "rescues_applied", 1, "rescue",
     "Sort out a crowded week with “Rescue my week”."),
    ("mastery_calibrated_mind", "Calibrated Mind", "neuro", "calibrated", 1, "gauge", "calibrated_sessions", 5, "sessions",
     "5 sessions that took as long as Syllabix expected, give or take 10%."),
    ("mastery_memory_keeper", "Memory Keeper", "neuro", "memory", 1, "brain", "reviews_done", 10, "reviews",
     "Rate how well you remembered it 10 times, after studying for an exam."),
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
        return f"{count(left, 'more session')} started before 8 in the morning"
    if metric == "night_sessions":
        return f"{count(left, 'more session')} started after 10 at night"
    if metric == "peak_sessions":
        return f"{count(left, 'more session')} in your peak hours" + (f" ({peak_label})" if peak_label else "")
    if metric == "flow_sessions":
        return f"One {FLOW_MIN_MINUTES}+ minute session without pausing"
    if metric == "rules_created":
        return "Type /rule in the Planner to write one"
    if metric == "rescues_applied":
        return "Use “Rescue my week” when a week gets crowded"
    if metric == "calibrated_sessions":
        return f"{count(left, 'more session')} that take{'s' if left == 1 else ''} as long as Syllabix expects"
    return count(left, "more review") + " after studying for an exam"          # reviews_done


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


def collect_mastery_stats(conn, user_id, tz, sample=False):
    """What there is to count. ``sample``: with the sample semester."""
    import scheduling_data
    now = datetime.now(tz)
    prefs = scheduling_data.get_prefs(conn, user_id)
    peak_s, peak_e = minutes_of_day(prefs["peak_start"]), minutes_of_day(prefs["peak_end"])
    since, reviews_before = _starts(conn, user_id)
    rows = conn.execute(
        """SELECT started_at, completed_at, duration_minutes, pause_count, total_paused_seconds, calibrated_minutes
             FROM focus_sessions
            WHERE user_id = %s AND status = 'completed' AND (%s OR NOT is_sample) AND completed_at >= %s""",
        (user_id, sample, since),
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
    stats["best_streak"] = streaks.grace_streak(days, now.date())["best"]
    one = lambda sql, *more: conn.execute(sql, (user_id, *more)).fetchone()["n"] or 0  # noqa: E731
    from_then = since.replace(tzinfo=timezone.utc)
    stats["rules_created"] = one("SELECT COUNT(*) AS n FROM symbolic_rules WHERE user_id = %s AND (%s OR NOT is_sample) AND created_at >= %s",
                                 sample, from_then)
    stats["rescues_applied"] = one("SELECT COUNT(*) AS n FROM rescue_proposals WHERE user_id = %s AND consumed_at >= %s", from_then)
    stats["reviews_done"] = max(0, one(REVIEWS, False) - reviews_before)
    if sample and since == THE_BEGINNING:                       # (a reset takes those of the sample away, too)
        stats["reviews_done"] += one(REVIEWS, True)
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


def _peak_hours(conn, user_id):
    """"9 AM–12 PM", from the scheduling preferences"""
    import scheduling_data
    import settings_store
    prefs, use_24h = scheduling_data.get_prefs(conn, user_id), settings_store.uses_24h(conn, user_id)
    return "–".join(clock_at(minutes_of_day(prefs[key]), use_24h).replace(":00 ", " ") for key in ("peak_start", "peak_end"))


def mastery_payload(conn, user_id):
    """Evaluate (unlocking anything newly earned) and return the badge list for the UI."""
    tz = user_zone(conn, user_id)
    stats = collect_mastery_stats(conn, user_id, tz)
    check_mastery(conn, user_id, stats)
    if conn.execute("SELECT has_sample_data FROM users WHERE id = %s", (user_id,)).fetchone()["has_sample_data"]:
        stats = collect_mastery_stats(conn, user_id, tz, sample=True)
    rows = conn.execute(
        """SELECT achievement_id, earned_at, seen_at FROM user_achievements
            WHERE user_id = %s AND achievement_id = ANY(%s)""",
        (user_id, list(MASTERY_IDS)),
    ).fetchall()
    earned = {r["achievement_id"]: r["earned_at"] for r in rows}
    unseen = {r["achievement_id"] for r in rows if r["seen_at"] is None}
    return {**evaluate(stats, earned, unseen, _peak_hours(conn, user_id)), "stats": stats}


def mark_seen(conn, user_id, ids):
    ids = [i for i in ids if i in MASTERY_IDS]
    if not ids:
        return 0
    return conn.execute(
        "UPDATE user_achievements SET seen_at = %s WHERE user_id = %s AND achievement_id = ANY(%s) AND seen_at IS NULL",
        (datetime.now(timezone.utc).replace(tzinfo=None), user_id, ids),
    ).rowcount


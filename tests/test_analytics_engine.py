"""Analytics hub aggregation (backend/analytics_engine.py) and Mastery badge evaluation
(backend/achievements.py), pure functions only, including brand-new-account edge cases.

    python -m pytest tests/test_analytics_engine.py -q
"""
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import achievements as ach
import analytics_engine as ae

TZ = ZoneInfo("America/New_York")
TODAY = date(2027, 3, 10)                       # a Wednesday
NOW = datetime(2027, 3, 10, 18, 0, tzinfo=TZ)


def at(days_ago, hour=10, minute=0):
    d = TODAY - timedelta(days=days_ago)
    return datetime(d.year, d.month, d.day, hour, minute, tzinfo=TZ)


def sess(days_ago, minutes=50, hour=10, course="calc", completed=True, task_id=1, paused=0.0, pauses=0):
    start = at(days_ago, hour)
    return ae.Session(start, start + timedelta(minutes=minutes + paused), minutes, completed, course, task_id, paused, pauses)


# ---------------------------------------------------------------------------- ranges
def test_ranges_and_previous_windows():
    r = ae.resolve_range("7d", TODAY)
    assert (r.start, r.end, r.days) == (TODAY - timedelta(days=6), TODAY, 7)
    assert (r.prev_start, r.prev_end) == (TODAY - timedelta(days=13), TODAY - timedelta(days=7))
    assert ae.resolve_range("30d", TODAY).days == 30
    assert ae.resolve_range("bogus", TODAY).key == "7d"
    term = ae.resolve_range("term", TODAY)
    assert term.start == date(2027, 1, 1) and term.label == "This term (since Jan 1)"
    assert ae.resolve_range("term", date(2027, 10, 1)).start == date(2027, 8, 15)
    assert ae.resolve_range("term", TODAY, semester_start=date(2027, 1, 19)).start == date(2027, 1, 19)
    everything = ae.resolve_range("all", TODAY, first_day=date(2026, 9, 1))
    assert everything.start == date(2026, 9, 1) and everything.prev_start is None
    assert ae.resolve_range("all", TODAY).days == 1                   # brand-new account


def test_pct_delta_never_divides_by_zero():
    assert ae.pct_delta(122, 100) == 22
    assert ae.pct_delta(80, 100) == -20
    assert ae.pct_delta(50, 0) is None and ae.pct_delta(0, 0) is None


# ---------------------------------------------------------------------------- streak with grace days
def days_ago(*ns):
    return [TODAY - timedelta(days=n) for n in ns]


def test_streak_basics_and_empty():
    assert ae.grace_streak([], TODAY)["current"] == 0
    assert ae.grace_streak([], TODAY)["status"] == "none"
    s = ae.grace_streak(days_ago(0, 1, 2, 3), TODAY)
    assert (s["current"], s["best"], s["status"]) == (4, 4, "active")
    assert ae.grace_streak(days_ago(1, 2, 3), TODAY)["status"] == "pending"     # study today to extend


def test_one_missed_day_is_bridged_by_a_grace_day():
    s = ae.grace_streak(days_ago(0, 1, 3, 4, 5), TODAY)       # day 2 missed
    assert s["current"] == 5 and s["grace_used"] == [(TODAY - timedelta(days=2)).isoformat()]
    assert s["grace_available"] is False and s["next_grace"] == (TODAY + timedelta(days=5)).isoformat()


def test_grace_covers_yesterday_but_not_two_missed_days():
    s = ae.grace_streak(days_ago(2, 3, 4), TODAY)              # yesterday missed: still alive
    assert s["status"] == "grace" and s["current"] == 3
    broken = ae.grace_streak(days_ago(3, 4, 5), TODAY)         # two missed days in a row
    assert broken["current"] == 0 and broken["status"] == "broken" and broken["best"] == 3
    gap2 = ae.grace_streak(days_ago(0, 3, 4), TODAY)           # a 2-day gap is never bridged
    assert gap2["current"] == 1 and gap2["best"] == 2


def test_only_one_grace_day_per_week():
    s = ae.grace_streak(days_ago(0, 2, 4, 5), TODAY)           # gaps at 1 and 3, only 2 days apart
    assert s["current"] == 1 and s["best"] == 3                # the first gap is bridged, the second isn't
    spaced = ae.grace_streak(days_ago(*[d for d in range(0, 16) if d not in (2, 10)]), TODAY)
    assert spaced["current"] == 14                             # gaps 8 days apart: both bridged


# ---------------------------------------------------------------------------- KPIs
def task(tid, est, actual, done_days_ago=None, due_days_ago=None, course="calc", calibrated=None):
    return ae.Task(tid, f"T{tid}", course, est,
                   due=at(due_days_ago, 23, 59) if due_days_ago is not None else None,
                   completed_at=at(done_days_ago, 15) if done_days_ago is not None else None,
                   actual=actual, calibrated=calibrated)


def test_kpis_with_deltas():
    sessions = [sess(1, 120), sess(2, 60), sess(9, 90), sess(3, 30, completed=False)]
    tasks = [task(1, 60, 75, done_days_ago=1, due_days_ago=0),       # on time
             task(2, 60, 120, done_days_ago=2, due_days_ago=3),      # late
             task(3, 30, 30, done_days_ago=10, due_days_ago=12)]     # previous window, late
    k = ae.kpis(sessions, tasks, ae.resolve_range("7d", TODAY), {"current": 2})
    assert k["focus"]["minutes"] == 180 and k["focus"]["hours"] == 3.0 and k["focus"]["sessions"] == 2
    assert k["focus"]["delta_pct"] == 100                     # 180 vs 90 (abandoned sessions don't count)
    assert k["on_time"] == {"on_time": 1, "total": 2, "rate": 50, "delta_pts": 50}
    assert k["accuracy"]["raw"] == 65 and k["accuracy"]["ran_long"] == 2   # (0.8 + 0.5) / 2


def test_estimate_accuracy_is_symmetric_and_calibrated():
    over = task(1, 100, 125, done_days_ago=0)     # 1.25x -> 80%
    under = task(2, 100, 80, done_days_ago=0)     # 0.8x  -> 80%
    acc = ae.estimate_accuracy([over, under], lambda d: True)
    assert acc["raw"] == 80 and acc["ran_long"] == 1 and acc["ran_short"] == 1
    cal = ae.estimate_accuracy([task(1, 100, 125, done_days_ago=0, calibrated=125)], lambda d: True)
    assert cal["raw"] == 80 and cal["calibrated"] == 100
    assert ae.estimate_accuracy([task(1, 60, 0, done_days_ago=0)], lambda d: True)["raw"] is None


def test_kpis_for_a_brand_new_account():
    k = ae.kpis([], [], ae.resolve_range("7d", TODAY), ae.grace_streak([], TODAY))
    assert k["focus"]["minutes"] == 0 and k["focus"]["delta_pct"] is None
    assert k["on_time"]["rate"] is None and k["accuracy"]["raw"] is None


# ---------------------------------------------------------------------------- heatmap
def test_heatmap_grid_levels_and_alignment():
    focus = {TODAY: 120, TODAY - timedelta(days=1): 30, TODAY - timedelta(days=2): 60, TODAY - timedelta(days=3): 90}
    h = ae.heatmap(focus, {TODAY: 2}, TODAY)
    assert len(h["cells"]) == 84 and h["weeks"] == 12
    assert date.fromisoformat(h["start"]).weekday() == 0                     # Monday-aligned columns
    cells = {c["date"]: c for c in h["cells"]}
    assert cells[TODAY.isoformat()]["level"] == 4 and cells[TODAY.isoformat()]["tasks"] == 2
    assert cells[(TODAY - timedelta(days=1)).isoformat()]["level"] == 1
    assert cells[(TODAY + timedelta(days=1)).isoformat()]["future"] is True
    assert h["active_days"] == 4 and h["total_minutes"] == 300 and not h["empty"]
    sunday = ae.heatmap({}, {}, TODAY, week_starts_monday=False)
    assert date.fromisoformat(sunday["start"]).weekday() == 6 and sunday["empty"]
    assert all(c["level"] == 0 for c in sunday["cells"])


# ---------------------------------------------------------------------------- energy, courses, retention
def test_energy_peak_window_prefers_clean_sessions():
    sessions = [sess(d, 50, hour=9) for d in range(4)] + [sess(d, 50, hour=10) for d in range(4)] \
        + [sess(d, 20, hour=20, paused=30, pauses=3) for d in range(4)] + [sess(5, 10, hour=21, completed=False)]
    e = ae.energy(sessions)
    assert e["ready"] and e["peak"]["start"] == 9 and e["peak"]["end"] == 11 and e["peak"]["label"] == "9–11 AM"
    assert e["hours"][9]["efficiency"] > e["hours"][20]["efficiency"] and e["hours"][3]["efficiency"] is None
    assert e["hours"][9]["minutes"] == 200


def test_energy_needs_a_few_sessions():
    e = ae.energy([sess(0, 50)])
    assert not e["ready"] and e["peak"] is None and e["sessions"] == 1
    assert ae.energy([])["hours"][0]["sessions"] == 0


def test_course_breakdown_and_non_judgmental_insights():
    sessions = [sess(1, 90, course="bio", task_id=1), sess(2, 40, course="history", task_id=2)]
    tasks = [task(1, 60, 90, course="bio"), task(2, 50, 40, done_days_ago=2, course="history")]
    out = ae.course_breakdown(tasks, sessions, ae.resolve_range("7d", TODAY).contains, {"bio": "Bio", "history": "History"},
                              {"bio": (1.25, 4), "history": (0.82, 3)})
    rows = {r["course"]: r for r in out["courses"]}
    assert rows["bio"]["ratio"] == 1.5 and rows["bio"]["focus_minutes"] == 90
    assert out["insights"][0] == "#Bio takes ~1.25× your estimate. MCTS already sizes its blocks to match."
    assert "quicker than you think" in rows["history"]["insight"]
    assert ae.course_insight("Chem", 1.04, 5) == "#Chem lands right on your estimates."
    assert ae.course_insight("Chem", 1.5, 1) is None                    # too little evidence to claim anything
    assert ae.course_breakdown([], [], lambda d: True, {}, {})["empty"]


def test_retention_bars_sort_weakest_first():
    units = [{"task_id": 1, "title": "Bio", "retrievability": 0.95, "next_review_at": NOW + timedelta(days=3)},
             {"task_id": 2, "title": "Chem", "retrievability": 0.7, "next_review_at": NOW - timedelta(hours=1)},
             {"task_id": 3, "title": "New", "retrievability": None, "next_review_at": NOW}]
    r = ae.retention(units, NOW)
    assert [u["title"] for u in r["units"]] == ["New", "Chem", "Bio"]
    assert r["units"][1]["level"] == "fading" and r["units"][1]["next_label"] == "due now"
    assert r["units"][2]["next_label"] == "in 3 days" and r["average"] == 82
    assert ae.retention([], NOW) == {"units": [], "empty": True, "average": None}


# ---------------------------------------------------------------------------- goal + wins
def test_goal_pacing_is_encouraging():
    monday = TODAY - timedelta(days=2)
    g = ae.goal_pacing(300, 840, TODAY, monday)
    assert g["percent"] == 36 and g["status"] == "on_pace"
    assert g["text"] == "On pace: 9h left to hit your weekly goal, about 1h 48m a day."
    behind = ae.goal_pacing(60, 840, TODAY, monday)
    assert behind["status"] == "behind" and behind["text"].startswith("13h left")
    done = ae.goal_pacing(900, 840, TODAY, monday)
    assert done["percent"] == 100 and done["status"] == "reached" and "1h to spare" in done["text"]
    assert ae.goal_pacing(0, 840, TODAY, monday)["percent"] == 0


def test_weekly_wins_from_real_data():
    sessions = [sess(1, 192, hour=9), sess(2, 60), sess(3, 30, paused=0.0)]
    tasks = [task(1, 30, 30, done_days_ago=1, due_days_ago=3), task(2, 30, 30, done_days_ago=2, due_days_ago=4),
             task(3, 30, 30, done_days_ago=1, due_days_ago=0), task(4, 30, 30, done_days_ago=2, due_days_ago=0)]
    w = ae.weekly_wins(sessions, tasks, TODAY, {"current": 4})
    assert not w["starter"] and len(w["items"]) == 3
    assert w["items"][0] == "Your best focus day was Tuesday (3h 12m)."
    assert w["items"][1] == "You cleared 2 overdue tasks this week."


def test_weekly_wins_for_a_new_account_are_starter_prompts():
    w = ae.weekly_wins([], [], TODAY, ae.grace_streak([], TODAY))
    assert w["starter"] and len(w["items"]) == 3 and all(isinstance(x, str) for x in w["items"])


def test_csv_export_rows():
    rng = ae.resolve_range("7d", TODAY)
    rows = ae.export_rows([sess(0, 45), sess(0, 15), sess(3, 30, completed=False)], [task(1, 30, 30, done_days_ago=0)], rng)
    assert len(rows) == 7 and rows[-1] == {"date": TODAY.isoformat(), "focus_minutes": 60, "sessions": 2, "tasks_completed": 1}
    assert ae.to_csv(rows).splitlines()[0] == "date,focus_minutes,sessions,tasks_completed"


# ---------------------------------------------------------------------------- Mastery badges
def test_badges_unlock_at_their_thresholds():
    stats = {"best_streak": 7, "longest_session": 75, "flow_sessions": 1, "rules_created": 1, "reviews_done": 9}
    out = ach.evaluate(stats)
    by = {b["id"]: b for b in out["badges"]}
    assert by["mastery_first_flame"]["unlocked"] and by["mastery_steady_rhythm"]["unlocked"]
    assert not by["mastery_unstoppable"]["unlocked"] and by["mastery_unstoppable"]["progress_label"] == "7 / 30 days"
    assert by["mastery_deep_diver"]["unlocked"] and by["mastery_flow_master"]["unlocked"] and by["mastery_rule_architect"]["unlocked"]
    assert by["mastery_memory_keeper"]["current"] == 9 and by["mastery_memory_keeper"]["hint"] == "1 more memory review"
    assert out["unlocked"] == 5 and out["total"] == 12
    assert {c["key"]: c["unlocked"] for c in out["categories"]} == {"consistency": 2, "focus": 2, "neuro": 1}


def test_next_closest_badge_is_the_most_achievable():
    out = ach.evaluate({"best_streak": 7, "reviews_done": 9, "early_sessions": 1})
    assert out["next"]["id"] == "mastery_memory_keeper"                  # 9 / 10 beats 7 / 30 and 1 / 3
    tiered = ach.evaluate({"best_streak": 2})
    assert tiered["next"]["id"] == "mastery_first_flame"                 # a higher tier is never "next" first


def test_persisted_badges_stay_unlocked_and_new_ones_are_flagged():
    earned = {"mastery_steady_rhythm": datetime(2027, 2, 1, 12, 0)}
    out = ach.evaluate({"best_streak": 0}, earned, unseen={"mastery_steady_rhythm"})
    by = {b["id"]: b for b in out["badges"]}
    assert by["mastery_steady_rhythm"]["unlocked"] and by["mastery_steady_rhythm"]["progress"] == 1.0
    assert by["mastery_steady_rhythm"]["earned_at"].startswith("2027-02-01")
    assert [b["id"] for b in out["new"]] == ["mastery_steady_rhythm"]


def test_brand_new_account_has_no_badges_and_a_starter_next_step():
    out = ach.evaluate({})
    assert out["unlocked"] == 0 and not out["new"]
    assert out["next"]["id"] == "mastery_flow_master" and out["next"]["hint"] == "One 25+ minute session without pausing"
    assert all(b["hint"] for b in out["badges"])
    everything = ach.evaluate({m[6]: m[7] for m in ach.MASTERY})
    assert everything["unlocked"] == 12 and everything["next"] is None

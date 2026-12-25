"""Analytics hub aggregation (backend/analytics_engine.py), pure functions only: ranges and
previous windows, grace-day streaks, KPIs and deltas, the 12-week heatmap, energy / peak window,
course calibration and insights, retention, goal pacing, weekly wins and CSV export, including
brand-new-account edge cases. Mastery badges live in test_achievements.py."""
import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import analytics_engine as ae
import streaks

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


def test_the_term_follows_the_academic_calendar_unless_the_student_said_when_it_began():
    starts = [(date(2027, 1, 1), date(2027, 1, 1)), (date(2027, 5, 31), date(2027, 1, 1)), (date(2027, 6, 1), date(2027, 6, 1)),
              (date(2027, 8, 14), date(2027, 6, 1)), (date(2027, 8, 15), date(2027, 8, 15)), (date(2027, 12, 31), date(2027, 8, 15))]
    assert [ae.term_start(today) for today, _ in starts] == [start for _, start in starts]
    assert ae.term_start(TODAY, date(2026, 3, 6)) == date(2026, 3, 6)                      # 369 days ago
    assert ae.term_start(TODAY, date(2026, 3, 5)) == ae.term_start(TODAY, date(2027, 3, 11)) == date(2027, 1, 1)   # too old, not yet


def test_pct_delta_never_divides_by_zero():
    assert ae.pct_delta(122, 100) == 22
    assert ae.pct_delta(80, 100) == -20
    assert ae.pct_delta(50, 0) is None and ae.pct_delta(0, 0) is None


# ---------------------------------------------------------------------------- streak with grace days
def days_ago(*ns):
    return [TODAY - timedelta(days=n) for n in ns]


def test_streak_basics_and_empty():
    assert streaks.grace_streak([], TODAY)["current"] == 0
    assert streaks.grace_streak([], TODAY)["status"] == "none"
    s = streaks.grace_streak(days_ago(0, 1, 2, 3), TODAY)
    assert (s["current"], s["best"], s["status"]) == (4, 4, "active")
    assert streaks.grace_streak(days_ago(1, 2, 3), TODAY)["status"] == "pending"     # study today to extend


def test_one_missed_day_is_bridged_by_a_grace_day():
    s = streaks.grace_streak(days_ago(0, 1, 3, 4, 5), TODAY)       # day 2 missed
    assert s["current"] == 5 and s["grace_used"] == [(TODAY - timedelta(days=2)).isoformat()]
    assert s["grace_available"] is False and s["next_grace"] == (TODAY + timedelta(days=5)).isoformat()


def test_grace_covers_yesterday_but_not_two_missed_days():
    s = streaks.grace_streak(days_ago(2, 3, 4), TODAY)              # yesterday missed: still alive
    assert s["status"] == "grace" and s["current"] == 3
    broken = streaks.grace_streak(days_ago(3, 4, 5), TODAY)         # two missed days in a row
    assert broken["current"] == 0 and broken["status"] == "broken" and broken["best"] == 3
    gap2 = streaks.grace_streak(days_ago(0, 3, 4), TODAY)           # a 2-day gap is never bridged
    assert gap2["current"] == 1 and gap2["best"] == 2


def test_only_one_grace_day_per_week():
    s = streaks.grace_streak(days_ago(0, 2, 4, 5), TODAY)           # gaps at 1 and 3, only 2 days apart
    assert s["current"] == 1 and s["best"] == 3                # the first gap is bridged, the second isn't
    spaced = streaks.grace_streak(days_ago(*[d for d in range(0, 16) if d not in (2, 10)]), TODAY)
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
    k = ae.kpis([], [], ae.resolve_range("7d", TODAY), streaks.grace_streak([], TODAY))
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


def test_a_peak_window_across_noon_names_both_halves_of_the_day():
    e = ae.energy([sess(d, 50, hour=h) for d in range(4) for h in (11, 12)])
    assert (e["peak"]["start"], e["peak"]["end"], e["peak"]["label"]) == (11, 13, "11 AM–1 PM")
    e = ae.energy([sess(d, 50, hour=h) for d in range(4) for h in (11, 12)], use_24h=True)
    assert e["peak"]["label"] == "11:00–13:00" and e["hours"][9]["label"] == "09:00"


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
    assert out["insights"][0] == "#Bio usually takes you longer than you think. New plans leave more time for it."
    assert rows["history"]["insight"] == "#History usually takes you less time than you think. New plans count on that."
    assert ae.course_insight("Chem", 1.04, 5) == "#Chem takes about as long as you think."
    assert not any(re.search(r"\d", text) for text in out["insights"])       # a second figure, for all time, used to stand below the one shown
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


def test_how_long_until_the_next_review():
    waits = [(0, "due now"), (-3, "due now"), (0.1, "in 1 h"), (5, "in 5 h"), (19.4, "in 19 h"), (20, "in 1 day"), (35, "in 1 day"), (37, "in 2 days")]
    assert [ae.relative_label(NOW + timedelta(hours=h), NOW) for h, _ in waits] == [label for _, label in waits]


# ---------------------------------------------------------------------------- goal + wins
MONDAY = TODAY - timedelta(days=2)


def test_goal_pacing_is_encouraging():
    g = ae.goal_pacing(300, 120, TODAY, MONDAY)
    assert g["percent"] == 36 and g["status"] == "on_pace" and g["target_minutes"] == 840
    assert g["text"] == "On pace: 9 h to go, about 1 h 48 min a day."
    behind = ae.goal_pacing(60, 120, TODAY, MONDAY)
    assert behind["status"] == "behind" and behind["text"] == "13 h to go, about 2 h 36 min a day."
    done = ae.goal_pacing(900, 120, TODAY, MONDAY)
    assert done["percent"] == 100 and done["status"] == "reached" and "1 h to spare" in done["text"]
    assert ae.goal_pacing(840, 120, TODAY, MONDAY)["text"] == "Weekly goal reached. Anything more is a bonus."
    assert ae.goal_pacing(0, 120, TODAY, MONDAY)["percent"] == 0


def test_the_goal_counts_the_days_somebody_studies_on():
    weekdays, sunday = range(5), MONDAY + timedelta(days=6)
    assert ae.goal_pacing(0, 120, TODAY, MONDAY, weekdays)["target_minutes"] == 600
    assert ae.goal_pacing(300, 120, TODAY, MONDAY, weekdays)["text"] == "On pace: 5 h to go, about 1 h 40 min a day."       # Wednesday to Friday
    assert ae.goal_pacing(400, 120, sunday, MONDAY, weekdays)["text"] == "3 h 20 min to go, about 3 h 20 min a day."


def test_the_goal_of_a_newcomer_starts_with_their_first_day():
    friday = MONDAY + timedelta(days=4)
    assert ae.goal_pacing(0, 120, friday, MONDAY, since=friday)["text"] == "6 h to go, about 2 h a day."
    assert ae.goal_pacing(0, 120, friday, MONDAY, since=friday - timedelta(days=30))["target_minutes"] == 840
    assert ae.goal_pacing(0, 120, MONDAY + timedelta(days=5), MONDAY, range(5), since=MONDAY + timedelta(days=5))["target_minutes"] == 120


def test_nobody_is_asked_for_an_impossible_day():
    saturday = MONDAY + timedelta(days=5)
    assert ae.goal_pacing(60, 120, saturday, MONDAY)["text"] == "13 h to go, and every session counts."


def test_weekly_wins_from_real_data():
    sessions = [sess(1, 192, hour=9), sess(2, 60), sess(3, 30, paused=0.0)]
    tasks = [task(1, 30, 30, done_days_ago=1, due_days_ago=3), task(2, 30, 30, done_days_ago=2, due_days_ago=4),
             task(3, 30, 30, done_days_ago=1, due_days_ago=0), task(4, 30, 30, done_days_ago=2, due_days_ago=0)]
    w = ae.weekly_wins(sessions, tasks, TODAY, {"current": 4})
    assert not w["starter"] and len(w["items"]) == 3
    assert w["items"][0] == "Your best focus day was Tuesday (3 h 12 min)."
    assert w["items"][1] == "You finished 2 tasks that had been waiting."


def test_a_quiet_week_still_has_something_to_say():
    w = ae.weekly_wins([sess(1, 20, paused=5)], [], TODAY, {"current": 1}, peak={"label": "9–11 AM"})
    assert w == {"items": ["Your best focus day was Tuesday (20 min).", "You do your clearest work around 9–11 AM."], "starter": False}


def test_reviews_are_a_win_as_well():
    assert ae.weekly_wins([], [], TODAY, {"current": 0}, reviews=1)["items"] == ["You kept 1 exam fresh in your memory with reviews."]


def test_weekly_wins_for_a_new_account_are_starter_prompts():
    w = ae.weekly_wins([], [], TODAY, streaks.grace_streak([], TODAY))
    assert w["starter"] and len(w["items"]) == 3 and all(isinstance(x, str) for x in w["items"])


def test_csv_export_rows():
    rng = ae.resolve_range("7d", TODAY)
    rows = ae.export_rows([sess(0, 45), sess(0, 15), sess(3, 30, completed=False)], [task(1, 30, 30, done_days_ago=0)], rng)
    assert len(rows) == 7 and rows[-1] == {"date": TODAY.isoformat(), "focus_minutes": 60, "sessions": 2, "tasks_completed": 1}
    assert ae.to_csv(rows).splitlines()[0] == "date,focus_minutes,sessions,tasks_completed"

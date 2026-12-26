"""The same question has the same answer on every page: how long the streak is, what comes next, how much was studied this week,
whether it is 5 PM or 17:00, and what a sample semester counts for."""
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from support.clock import noon_zone

HERE = noon_zone()
NOW = datetime.now(ZoneInfo(HERE))
TWELVE_HOURS = re.compile(r"\d ?(AM|PM)\b")


def day(days):
    return (NOW + timedelta(days=days)).date()


def utc(moment):
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


@pytest.fixture
def student(make_client, seed, sql):
    """A student for whom it is a little after noon. ``studied(days ago, minutes)``, ``block(task, hours from now, minutes)``."""
    c = make_client(HERE)

    def studied(days_ago, minutes=30, **cols):
        end = NOW - timedelta(days=days_ago, minutes=1)
        return seed.focus_session(c.user_id, duration_minutes=minutes, started_at=utc(end - timedelta(minutes=minutes)), completed_at=utc(end), **cols)

    def block(task, hours, minutes=50):
        start = NOW + timedelta(hours=hours)
        return seed.event(c.user_id, "Study: it", utc(start), utc(start + timedelta(minutes=minutes)), source="ai", planner_task_id=task)
    c.studied, c.block = studied, block
    c.task = lambda title, **cols: seed.task(c.user_id, title, **cols)
    c.after = lambda task, needed: sql.insert("task_dependencies", returning="task_id", user_id=c.user_id, task_id=task, depends_on_task_id=needed)
    c.page = lambda path: " ".join(c.raw.get(path).get_data(as_text=True).split())
    c.set = lambda **changes: c.post("/api/settings", json={"changes": changes})

    def take_the_sample():
        sql("UPDATE users SET onboarding_completed = FALSE WHERE id = %s", c.user_id)
        assert c.post("/api/onboarding/complete", {"study_mode": "balanced", "sample": "semester"}).get_json()["has_sample_data"]
    c.take_the_sample = take_the_sample
    c.next_up = lambda: re.search(r'<p class="next-title">(.*?)</p> <p class="insp-note">(.*?)</p> <a href="/focus\?task_id=(\d+)"', c.page("/dashboard")).groups()
    return c


# --------------------------------------------------------------------------- the streak
def test_one_missed_day_is_forgiven_on_every_page(student):
    """The dashboard used to say 3 days, Focus "best 6", Analytics 9 and, two cards further down, "Longest run 6 days"."""
    for days_ago in (0, 1, 2, 4, 5, 6, 7, 8, 9):
        student.studied(days_ago)
    student.studied(3, status="abandoned")                                                # giving up is no study day,
    student.studied(3, minutes=0)                                                         # and neither is a session without a minute
    stats, page = student.get("/get_study_stats").get_json(), student.get("/api/analytics/summary").get_json()
    assert (stats["current_streak"], stats["best_streak"]) == (9, 9)
    assert (page["kpis"]["streak"]["current"], page["kpis"]["streak"]["best"], page["heatmap"]["longest_streak"]) == (9, 9, 9)
    assert re.search(r"Streak</span> <span class=\"metric-value\">(\d+)", student.page("/dashboard"))[1] == "9"
    assert "9 days in your current rhythm" in student.page("/weekly-reset")
    assert next(b for b in student.get("/api/achievements").get_json()["badges"] if b["id"] == "mastery_steady_rhythm")["unlocked"]


def test_nobody_starts_with_a_streak(student):
    stats = student.get("/get_study_stats").get_json()
    assert (stats["current_streak"], stats["best_streak"]) == (0, 0)


# --------------------------------------------------------------------------- what comes next
def test_next_up_is_the_same_on_the_dashboard_and_in_focus_mode(student):
    """It used to be the highest priority there, even if it was due in three weeks, and the next study block here."""
    student.task("Research paper", priority=1, due_date=day(21).isoformat(), due_time="17:00")
    sheet = student.task("Chemistry worksheet", priority=3, due_date=day(1).isoformat(), estimated_minutes=30)
    student.block(sheet, 3, 25)
    first = student.get("/focus/cockpit").get_json()["queue"][0]
    at = (NOW + timedelta(hours=3)).strftime("%I:%M %p").lstrip("0")
    assert (first["title"], first["label"], first["minutes"], first["live"]) == ("Chemistry worksheet", f"Today {at}", 25, False)
    assert student.next_up() == ("Chemistry worksheet", f"Today {at} · 25 min", str(sheet))


def test_what_is_up_next_can_be_started(student):
    report = student.task("Write the report", priority=1, due_date=day(2).isoformat())
    data = student.task("Analyze the data", priority=3)
    lab = student.task("Do the lab", priority=3)
    student.after(report, data)
    student.after(data, lab)
    student.block(report, -0.2)                                                           # its study block has begun
    queue = student.get("/focus/cockpit").get_json()["queue"]
    assert [(item["title"], item["label"]) for item in queue[:2]] == [("Do the lab", "Needed for “Analyze the data”"),
                                                                      ("Analyze the data", "Needed for “Write the report”")]
    assert (queue[2]["title"], queue[2]["live"]) == ("Write the report", True) and queue[2]["label"].startswith("Now · until ")
    assert student.next_up()[0] == "Do the lab" and len(queue) == 3
    student.post(f"/planner/toggle/{lab}")
    assert student.next_up()[0] == "Analyze the data"
    student.post(f"/planner/toggle/{data}")
    assert student.next_up()[0] == "Write the report"


def test_a_step_waits_for_what_its_task_waits_for_and_stands_for_it(student):
    project = student.task("Science project", due_date=day(5).isoformat())
    step = student.task("Build the model", parent_id=project)
    topic = student.task("Get the topic approved")
    student.after(project, topic)
    student.block(step, 2)
    assert [item["title"] for item in student.get("/focus/cockpit").get_json()["queue"]] == ["Get the topic approved", "Build the model"]


def test_the_queue_is_short_even_if_much_has_to_come_first(student):
    chain = [student.task(f"Part {n}") for n in range(8)]
    for later, earlier in zip(chain, chain[1:]):
        student.after(later, earlier)
    student.block(chain[0], 1)
    queue = student.get("/focus/cockpit").get_json()["queue"]
    assert len(queue) == 5 and [item["title"] for item in queue] == [f"Part {n}" for n in (7, 6, 5, 4, 3)]


@pytest.mark.parametrize("days, due_time, label", [
    (0, "23:30", "Due today 11:30 PM"), (1, None, "Due tomorrow"), (-1, "09:00", "Was due yesterday"), (21, "17:00", None), (21, None, None), (3, "17:00", None)])
def test_a_deadline_names_a_day_that_can_only_be_one(student, days, due_time, label):
    """ "Due Fri 5:00 PM" was in three weeks."""
    student.task("Paper", due_date=day(days).isoformat(), due_time=due_time, estimated_minutes=45)
    there = day(days)
    date = f"{there:%b} {there.day}"
    expected = label or (f"Due {there:%a} 5:00 PM" if days == 3 else f"Due {date}, 5:00 PM" if due_time else f"Due {date}")
    assert student.get("/focus/cockpit").get_json()["queue"][0]["label"] == expected
    assert student.next_up()[1] == f"{expected} · 45 min"


# --------------------------------------------------------------------------- this week
@pytest.mark.parametrize("starts_on", ["sunday", "monday"])
def test_this_week_begins_when_the_students_week_begins(student, starts_on):
    """Focus Mode counted the last seven days and Analytics since Sunday, both as "this week"."""
    student.set(week_start=starts_on)
    for days_ago in range(8):
        student.studied(days_ago, 10 + days_ago)
    so_far = (NOW.weekday() + (starts_on == "sunday")) % 7 + 1
    expected = sum(10 + days_ago for days_ago in range(so_far))
    assert student.get("/get_study_stats").get_json()["weekly_minutes"] == expected
    assert student.get("/api/analytics/summary").get_json()["goal"]["done_minutes"] == expected
    assert "this week" not in re.search(r'<section [^>]*data-slot="focus-velocity".*?</section>', student.page("/dashboard"))[0]


def test_the_goal_of_the_first_week_asks_for_the_days_that_are_left(student):
    """Somebody who signed up on a Friday read "about 7h a day"."""
    student.set(week_start="monday")
    goal = student.get("/api/analytics/summary").get_json()["goal"]
    left = 7 - NOW.weekday()
    assert goal["target_minutes"] == 120 * left and goal["text"].endswith("about 2 h a day.")


def test_the_goal_leaves_out_the_days_off(student):
    student.studied(30)
    assert student.get("/api/analytics/summary").get_json()["goal"]["target_minutes"] == 840
    student.post("/api/intelligence/preferences", {"work_days": [0, 2, 4]})
    assert student.get("/api/analytics/summary").get_json()["goal"]["target_minutes"] == 360


# --------------------------------------------------------------------------- the clock
def test_the_24_hour_clock_is_used_wherever_a_time_is_shown(student):
    essay = student.task("Essay", due_date=day(0).isoformat(), due_time="23:30", estimated_minutes=60)
    student.block(essay, 2)
    for days_ago in range(1, 5):
        student.studied(days_ago, 40, task_id=essay)
    session = student.post("/focus/start", json={"task_id": essay, "planned_minutes": 25}).get_json()["session_id"]
    lunch = student.task("Reading", due_date=day(1).isoformat())
    student.block(lunch, 0.3)

    def everything():
        cockpit = student.get(f"/focus/cockpit?task_id={essay}").get_json()
        analytics = student.get("/api/analytics/summary").get_json()
        rescue = student.post("/api/rescue/propose", json={}).get_json()
        drift = student.get(f"/focus/drift?session_id={session}&extended=1").get_json()
        return [cockpit["queue"][0]["label"], cockpit["task"]["why"]["headline"], *cockpit["task"]["why"]["detail"], drift["message"],
                analytics["energy"]["peak"]["label"], analytics["energy"]["hours"][15]["label"], *analytics["wins"]["items"],
                *[b["hint"] for b in student.get("/api/achievements").get_json()["badges"] if b["hint"]],
                *[h["when"] for plan in rescue["plans"] for h in plan["highlights"]], student.next_up()[1]]
    for clock_setting, there in ("12h", True), ("24h", False):
        student.set(time_format=clock_setting)
        shown = everything()
        assert any(TWELVE_HOURS.search(text) for text in shown) is there, shown
        assert any(re.search(r"\b\d\d:\d\d\b", text) and not TWELVE_HOURS.search(text) for text in shown) is not there, shown


# --------------------------------------------------------------------------- the sample semester
def test_a_sample_semester_counts_everywhere_until_it_is_cleared(student, sql):
    """28 days of streak, but "0 tasks, 0 min" in the Weekly Reset and none of the badges."""
    student.take_the_sample()
    look = student.page("/weekly-reset")
    figures = [int(n) for n in re.findall(r"<dd>(\d+) <small>", look)]
    assert figures[0] >= 8 and figures[1] >= 6 and "7 <small>of 7" in look
    badges = student.get("/api/achievements").get_json()
    shown = {b["name"] for b in badges["badges"] if b["unlocked"]}
    assert {"First Flame", "Steady Rhythm", "Deep Diver", "Early Bird", "Flow Master", "Rule Architect"} <= shown and "Rescue Pilot" not in shown
    assert next(b for b in badges["badges"] if b["name"] == "Memory Keeper")["current"] == 9
    assert badges["new"] == [] and student.get("/api/settings/usage").get_json()["achievements"] == badges["unlocked"]
    assert 'id="resetCard"' not in student.page("/dashboard")                             # but nobody has to look back at it
    assert sql.scalar("SELECT COUNT(*) FROM user_achievements WHERE user_id = %s", student.user_id) == 0
    student.post("/api/onboarding/clear-sample", json={})
    assert student.get("/api/achievements").get_json()["unlocked"] == 0
    assert "A quiet week." in student.page("/weekly-reset")


def test_a_reset_takes_the_badges_of_the_sample_away_as_well(student):
    student.take_the_sample()
    shown = student.get("/api/achievements").get_json()["unlocked"]
    assert shown >= 6 and student.post("/api/settings/data/achievements", json={"confirm": True}).get_json()["removed"] == shown
    after = student.get("/api/achievements").get_json()
    assert after["unlocked"] == 0 and not any(b["current"] for b in after["badges"])


def test_the_dashboard_offers_the_reset_as_soon_as_something_is_the_students_own(student):
    student.take_the_sample()
    student.set(week_start="monday")
    last_week = NOW.weekday() + 3
    assert 'id="resetCard"' not in student.page("/dashboard")
    student.studied(last_week)
    assert 'id="resetCard"' in student.page("/dashboard")


# --------------------------------------------------------------------------- the plan and what the Planner says about it
def test_syllabix_does_not_criticize_its_own_plan(student, sql):
    """Rebalance filled days up to the daily limit (4 h), and the Planner called every day above 1.3 times the usual pace overloaded."""
    for days_ago in range(1, 7):
        student.studied(days_ago, 90)
    for n in range(4):
        student.task(f"Reading {n}", estimated_minutes=200, due_date=day(9 + n).isoformat())

    def plan(**more):
        reply = student.post("/api/intelligence/rebalance", {"horizon_days": 14, **more}).get_json()
        assert student.post("/api/intelligence/rebalance/apply", {"proposal_id": reply["proposal_id"]}).status_code == 200
        days = {}
        for block in reply["options"][0]["blocks"]:
            days[block["date"]] = days.get(block["date"], 0) + block["minutes"]
        return reply["pace"], max(days.values()), student.get("/api/risk/summary").get_json()
    words, fullest, risk = plan()
    assert words == "Your days stay about as full as usual: up to 1 h 40 min of study." and fullest <= 100
    assert risk["summary"]["spike_days"] == 0 and not risk["summary"]["rescue_recommended"], risk["summary"]
    student.task("Term paper", estimated_minutes=420, due_date=day(2).isoformat(), due_time="23:00", priority=1)      # now a deadline needs more
    words, fullest, risk = plan()
    assert re.fullmatch(r"Up to (3 h 20 min|4 h) of study a day\. With 1 h 40 min, about your usual pace, more work would miss its deadline\.", words) and 100 < fullest <= 240
    assert risk["summary"]["spike_days"] == 0, risk["summary"]                              # full, but nothing Syllabix would warn about
    start = (NOW + timedelta(days=3)).replace(hour=9, minute=0)                             # five hours put there by hand are too much, though
    student.block(student.task("Reading by hand"), (start - NOW).total_seconds() / 3600, 300)
    summary = student.get("/api/risk/summary").get_json()["summary"]
    assert summary["spike_days"] == 1 and "1 day over your limit" in summary["headline"]


def test_what_analytics_says_is_missing_is_what_rebalance_week_plans(student, sql):
    """One source: the minutes, the blocks and the deadlines are those of the scheduler, also for one course alone."""
    for title, subject, minutes, days in (("Essay", "English", 60, 3), ("Lab", "Biology", 45, 4), ("Poster", "Biology", 30, 30)):
        assert student.post("/planner/add", json={"title": title, "subject": subject, "estimated_minutes": minutes,
                                                  "due_date": day(days).isoformat()}).status_code == 201
    ahead = lambda query="": student.get(f"/api/analytics/summary{query}").get_json()["ahead"]
    before = ahead()
    assert [t["title"] for t in before["tasks"]] == ["Essay", "Lab"] and before["this_week"]                 # the poster has time
    assert (before["needed_minutes"], before["unplanned_minutes"], before["late_minutes"]) == (105, 105, 0)
    plan = student.post("/api/intelligence/rebalance", json={"horizon_days": 7}).get_json()
    assert student.post("/api/intelligence/rebalance/apply", json={"proposal_id": plan["proposal_id"], "option": plan["best"]}).status_code == 200
    after, blocks = ahead(), sql("SELECT start_time, end_time FROM events WHERE user_id = %s AND planner_task_id IS NOT NULL", student.user_id)
    assert (after["unplanned_minutes"], after["late_minutes"]) == (0, 0)
    minutes = sum((datetime.fromisoformat(b["end_time"]) - datetime.fromisoformat(b["start_time"])).total_seconds() / 60 for b in blocks)
    assert sum(d["planned_minutes"] for d in after["days"]) == minutes >= 135
    biology = ahead("?course=biology")
    assert [t["title"] for t in biology["tasks"]] == ["Lab"] and 0 < sum(d["planned_minutes"] for d in biology["days"]) < minutes

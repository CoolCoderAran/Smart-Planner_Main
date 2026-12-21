"""Syllabix Intelligence v2: the MCTS scheduler (prerequisites, hidden calendars, all-day busy vs
free, working hours/days, buffers, churn, alternatives, calibration, budget, DST)."""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from intel_common import check, summary, raises, new_user, app
import mcts_scheduler
from mcts_scheduler import CalendarEvent, SchedulerConfig, TaskSpec, optimize, split_chunks
import scheduling_data

TZ = ZoneInfo("America/New_York")
NOW = datetime(2026, 12, 21, 7, 0, tzinfo=TZ)          # Monday 07:00 local

def cfg(**kw):
    base = dict(tz=TZ, now=NOW, horizon_days=7, iterations=300, time_budget_ms=2000, seed=11,
                work_start=9 * 60, work_end=18 * 60, peak_start=9 * 60, peak_end=12 * 60,
                buffer_minutes=15, block_minutes=60, max_daily_minutes=300)
    base.update(kw)
    return SchedulerConfig(**base)

def at(day, hour, minute=0):
    return (NOW + timedelta(days=day)).replace(hour=hour, minute=minute, second=0, microsecond=0)

def spans(option, task_id=None):
    return [(datetime.fromisoformat(b["start"]), datetime.fromisoformat(b["end"]))
            for b in option["blocks"] if task_id is None or b["task_id"] == task_id]


print("== prerequisites finish before dependents start (even when the dependent is more urgent)")
tasks = [TaskSpec(2, "Exam prep", 180, deadline=at(3, 17), priority=1, difficulty=3, depends_on=(1,)),
         TaskSpec(1, "Read chapters", 120, deadline=at(5, 17), priority=3, difficulty=1),
         TaskSpec(3, "Problem set", 120, deadline=at(4, 17), priority=2, depends_on=(1, 2))]
result = optimize(tasks, [], cfg())
check("at least one option returned", bool(result.options))
ok = True
for option in result.options:
    end1 = max(e for _s, e in spans(option, 1)); end2 = max(e for _s, e in spans(option, 2))
    ok &= (option["components"]["prereq"] == 1.0 and end1 <= min(s for s, _e in spans(option, 2))
           and max(end1, end2) <= min(s for s, _e in spans(option, 3)) and not option["unscheduled"])
check("every option keeps 1 -> 2 -> 3 ordering and schedules everything", ok)

print("== hidden calendars are ignored for busy time")
blocker = dict(start=at(1, 8), end=at(1, 19), transparency="opaque")
essay = [TaskSpec(1, "Essay", 240, deadline=at(1, 23), priority=1)]
only_tue = cfg(horizon_days=2, work_days=(1,))
hidden = optimize(essay, [CalendarEvent(1, calendar_hidden=True, **blocker)], only_tue)
visible = optimize(essay, [CalendarEvent(1, calendar_hidden=False, **blocker)], only_tue)
check("hidden busy event: all 240 min scheduled, none late",
      sum(b["minutes"] for b in hidden.options[0]["blocks"]) == 240 and hidden.options[0]["late_blocks"] == 0)
check("visible busy event: nothing fits, 240 min unscheduled",
      visible.options[0]["blocks"] == [] and visible.options[0]["unscheduled"][0]["minutes"] == 240)

print("== all-day: opaque blocks the day, transparent (e.g. a holiday marked free) does not")
project = [TaskSpec(1, "Project", 600, deadline=at(6, 18), priority=2)]
busy_day = CalendarEvent(1, start=at(1, 0), end=at(2, 0), is_all_day=True, transparency="opaque")
free_day = CalendarEvent(2, start=at(2, 0), end=at(3, 0), is_all_day=True, transparency="transparent")
result = optimize(project, [busy_day, free_day], cfg(max_daily_minutes=120))
days_used = {datetime.fromisoformat(b["start"]).date() for b in result.options[0]["blocks"]}
metrics = {m["date"]: m for m in result.options[0]["day_metrics"]}
check("no study on the opaque all-day date", at(1, 0).date() not in days_used)
check("opaque all-day date has zero capacity", metrics[at(1, 0).date().isoformat()]["capacity_minutes"] == 0)
check("transparent all-day date keeps capacity", metrics[at(2, 0).date().isoformat()]["capacity_minutes"] > 0)

print("== working hours, working days and buffers")
events = [CalendarEvent(1, start=at(0, 10), end=at(0, 11)), CalendarEvent(2, start=at(1, 13), end=at(1, 14, 30))]
many = [TaskSpec(i, f"Task {i}", 150, deadline=at(6, 17), priority=1 + i % 3) for i in range(1, 6)]
c = cfg(work_days=(0, 1, 2, 3, 4), buffer_minutes=20)
result = optimize(many, events, c)
bad = []
for option in result.options:
    sp = sorted(spans(option))
    if not sp: bad.append("empty")
    for s, e in sp:
        if s.weekday() not in c.work_days: bad.append(("weekday", s))
        if not (9 * 60 <= s.hour * 60 + s.minute and e.hour * 60 + e.minute <= 18 * 60): bad.append(("hours", s))
        if s.date() != e.date(): bad.append(("spans days", s))
        for event in events:
            if not (e + timedelta(minutes=20) <= event.start or s >= event.end + timedelta(minutes=20)):
                bad.append(("buffer", s))
    for (_s1, e1), (s2, _e2) in zip(sp, sp[1:]):
        if s2 < e1 + timedelta(minutes=20): bad.append(("gap", s2))
check("blocks stay in working hours/days with 20-min buffers everywhere", not bad, bad[:3])
check("buffer below the 10-minute minimum is rejected",
      raises(ValueError, optimize, [TaskSpec(1, "x", 60)], [], cfg(buffer_minutes=5)))

print("== own study blocks are movable, deadlines, peak hours, churn")
study = CalendarEvent(10, start=at(0, 9), end=at(0, 18), is_study_block=True, task_id=1)
result = optimize([TaskSpec(1, "Revise", 60, deadline=at(0, 17), priority=1)], [study], cfg(horizon_days=1))
check("existing future study blocks don't block re-planning", bool(result.options[0]["blocks"]))
feasible = optimize([TaskSpec(1, "Lab", 120, deadline=at(1, 12), priority=1)], [], cfg())
check("feasible deadline met", feasible.options[0]["late_blocks"] == 0 and feasible.options[0]["components"]["deadline"] == 1.0)
late = optimize([TaskSpec(1, "Overdue", 60, deadline=at(-1, 12), priority=1)], [], cfg())
check("impossible deadline flagged late with a warning",
      late.options[0]["late_blocks"] == 1 and any("past its deadline" in w for w in late.warnings))
hard = optimize([TaskSpec(1, "Hard proofs", 120, deadline=at(3, 18), priority=1, difficulty=3)], [], cfg())
check("hard tasks land in peak hours", all(b["in_peak"] for b in hard.options[0]["blocks"]))
kept = optimize([TaskSpec(1, "Essay", 60, deadline=at(4, 18), priority=2)], [], cfg(),
                existing_blocks=[(1, at(0, 15), at(0, 16))])
rec = next(o for o in kept.options if o["key"] == "recommended")
check("minimal churn keeps an existing near block where it is",
      rec["moved_near_blocks"] == 0 and (rec["blocks"][0]["start"], rec["blocks"][0]["end"]) == (at(0, 15).isoformat(), at(0, 16).isoformat()))

print("== alternatives, metrics, budget, determinism")
fifteen = [TaskSpec(i, f"T{i}", 90 + 30 * (i % 4), deadline=at(2 + i % 5, 17), priority=1 + i % 3,
                    difficulty=1 + i % 3, depends_on=((i - 1,) if i % 3 == 0 else ())) for i in range(1, 16)]
result = optimize(fifteen, [], cfg(iterations=100000, time_budget_ms=250, horizon_days=14))
check("250 ms wall-clock budget honoured", result.elapsed_ms < 600, result.elapsed_ms)
check("iterations ran and reward in [0,1]", result.iterations > 0 and 0.0 <= result.reward <= 1.0)
check("first option is Recommended and best", result.options[0]["key"] == "recommended" == result.best)
check("every option has 14 day metrics and all reward components",
      all(len(o["day_metrics"]) == 14
          and {"scheduled_minutes", "capacity_minutes", "load_ratio", "risk", "risk_level"} <= set(o["day_metrics"][0])
          and set(o["components"]) == {"deadline", "prereq", "peak", "balance", "churn", "earliness", "calibration"}
          for o in result.options))
seven = [TaskSpec(i, f"T{i}", 100, deadline=at(1 + i % 4, 17), priority=1 + i % 3) for i in range(1, 8)]
a, b = optimize(seven, [], cfg(iterations=200, time_budget_ms=10_000)), optimize(seven, [], cfg(iterations=200, time_budget_ms=10_000))
check("deterministic for a fixed seed and iteration budget", [o["blocks"] for o in a.options] == [o["blocks"] for o in b.options])
check("split_chunks merges tiny tails and has a 15-min floor",
      split_chunks(130, 50, 240) == [50, 50, 30] and split_chunks(105, 50, 240) == [50, 55] and split_chunks(5, 50, 240) == [15])
three = [TaskSpec(1, "Midterm review", 360, deadline=at(6, 17), priority=1, difficulty=3),
         TaskSpec(2, "Essay", 240, deadline=at(6, 17), priority=2),
         TaskSpec(3, "Reading", 180, deadline=at(6, 17), priority=3, difficulty=1)]
result = optimize(three, [], cfg(iterations=600))
labels = [o["label"] for o in result.options]
signatures = {tuple((b["task_id"], b["start"]) for b in o["blocks"]) for o in result.options}
check("2-3 distinct named alternatives",
      labels[0] == "Recommended" and 2 <= len(labels) <= 3
      and set(labels[1:]) <= {"Balanced Pacing", "Front-Loaded Before Exams"} and len(signatures) == len(labels), labels)

print("== focus-velocity calibration")
tight = [TaskSpec(1, "Essay", 240, deadline=at(0, 15), priority=1)]
reliable = optimize(tight, [], cfg(horizon_days=1, velocity_cv=0.05))
shaky = optimize(tight, [], cfg(horizon_days=1, velocity_cv=1.0))
check("uncertain estimates score lower calibration for a deadline-hugging plan",
      0.0 <= shaky.options[0]["components"]["calibration"] < reliable.options[0]["components"]["calibration"] <= 1.0)

print("== DST: a block time skipped by spring-forward becomes a real instant")
dst_cfg = cfg(now=datetime(2027, 3, 13, 7, 0, tzinfo=TZ))
day0 = dst_cfg.now.date()
spring = mcts_scheduler._abs_to_dt(1 * 24 * 60 + 2 * 60 + 30, dst_cfg, day0)     # 2027-03-14 02:30 doesn't exist
check("02:30 on spring-forward day maps to 03:30 EDT", (spring.hour, spring.minute, spring.utcoffset()) == (3, 30, timedelta(hours=-4)), spring)
normal = mcts_scheduler._abs_to_dt(1 * 24 * 60 + 10 * 60, dst_cfg, day0)
check("ordinary times are unchanged", (normal.hour, normal.minute) == (10, 0), normal)

print("== load_inputs clamps the search budget to 500-2000 iterations / 250-500 ms")
uid = new_user()
with app.app_context():
    import db
    conn = db.get_db()
    *_x, big, _m = scheduling_data.load_inputs(conn, uid, overrides={"iterations": 100000, "time_budget_ms": 9000})
    *_x, small, _m = scheduling_data.load_inputs(conn, uid, overrides={"iterations": 3, "time_budget_ms": 5})
    *_x, default, _m = scheduling_data.load_inputs(conn, uid)
check("too-large budget clamped", (big.iterations, big.time_budget_ms) == (2000, 500))
check("too-small budget clamped", (small.iterations, small.time_budget_ms) == (500, 250))
check("defaults inside the window, buffer 15", 500 <= default.iterations <= 2000 and 250 <= default.time_budget_ms <= 500
      and default.buffer_minutes == 15)

summary()

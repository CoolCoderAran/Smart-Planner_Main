"""Python against the Go sidecar, on the same work, through the same functions the app calls.

    cd engine-go && go build -o /tmp/engine ./cmd/engine && cd .. && python engine-go/bench.py /tmp/engine

Each side runs in a process of its own, one after the other. Wherever the clock doesn't decide when to stop,
the results must be equal, or the benchmark fails."""
import argparse
import dataclasses
import hashlib
import json
import os
import random
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta
from time import perf_counter
from types import SimpleNamespace
from zoneinfo import ZoneInfo

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path[:0] = [os.path.join(ROOT, "backend"), os.path.join(ROOT, "tests")]
os.environ.setdefault("SECRET_KEY", "benchmark")
os.environ.setdefault("DATABASE_URL", "postgresql://unused")

NOW = datetime(2027, 1, 4, 8, tzinfo=ZoneInfo("America/New_York"))
COURSES = ["Math", "History", "Biology", "Chemistry", "Physics", "Economics", "Spanish", "Art", "Statistics", "CS 101"]
TEN_RULES = ["no-late-math", "exam-recovery", "short-days", "weekends-off", "afternoon-history", "fewer-switches", "budget", "peak-first",
             "slow-courses-early", "due-soon"]


def semester(count, seed=0):
    """``count`` tasks in ten courses, a third of them waiting for others, and a full calendar."""
    from mcts_scheduler import CalendarEvent, TaskSpec
    rng = random.Random(seed)
    tasks, by_course = [], {}
    for i in range(1, count + 1):
        course = rng.choice(COURSES)
        earlier = by_course.setdefault(course, [])
        deps = tuple(rng.sample(earlier, min(len(earlier), rng.choice([0, 0, 1, 2])))) if rng.random() < 0.6 else ()
        tasks.append(TaskSpec(i, f"{course} task {i}", rng.choice([25, 50, 50, 90, 120]), NOW + timedelta(hours=rng.randrange(12, 24 * 28)),
                              rng.choice([1, 2, 2, 3]), rng.choice([1, 2, 3]), deps, course))
        earlier.append(i)
    events = [CalendarEvent(d * 10 + n, NOW.replace(hour=h) + timedelta(days=d), NOW.replace(hour=h, minute=50) + timedelta(days=d), title=title)
              for d in range(28) if (NOW + timedelta(days=d)).weekday() < 5 for n, (h, title) in enumerate([(10, "Lecture"), (13, "Lab"), (15, "Midterm exam")][: 2 + (d % 7 == 2)])]
    return tasks, events


def config(**changes):
    from mcts_scheduler import SchedulerConfig
    return SchedulerConfig(**{"tz": NOW.tzinfo, "now": NOW, **changes})


def rule_check():
    """1,000 rule evaluations, the way the planner checks its tasks: ten rules, ten tasks, ten slots."""
    import planner_view
    from lisp_engine import Now, Prefs, Slot, State, Task, UserProfile
    from mcts_scheduler import _to_abs
    from support.weeks import rule_bindings
    from symbolic_policy import by_day, rule_events
    specs, events = semester(10)
    cfg, day0 = config(horizon_days=7), NOW.date()
    events = rule_events(events, cfg, day0, _to_abs)
    state, prefs = State(by_day(events, 7)), Prefs(540, 1260, 540, 720, 240, 50)
    tasks = [Task(t.id, t.title, t.course, t.priority, t.difficulty, t.remaining_minutes, _to_abs(t.deadline, cfg, day0), t.depends_on) for t in specs]
    grid = [(d * 1440 + h * 60, d * 1440 + h * 60 + 50) for d in range(5) for h in (11, 19)]
    context = SimpleNamespace(bindings=rule_bindings(random.Random(1), TEN_RULES), events=events, cfg=cfg, grid=lambda: grid,
                              values=lambda task, s, e: (task, Slot(s, e, s // 1440, 60, ""), state, None, prefs, Now(480), UserProfile()))
    return lambda _n: planner_view._rule_findings(context, tasks)


def schedule(count, iterations):
    """A search of a fixed length: how long it takes to get the very same plans."""
    import mcts_scheduler
    from support.weeks import rule_bindings
    tasks, events = semester(count)
    rules = rule_bindings(random.Random(1), TEN_RULES)

    def run(n):
        out = mcts_scheduler.optimize(tasks, events, config(iterations=iterations, time_budget_ms=10**6, seed=n), rules=rules)
        return dataclasses.replace(out, elapsed_ms=0)
    return run


def rebalance(count):
    """What a student waits for: the app's own limits decide when the search stops."""
    import mcts_scheduler
    from support.weeks import rule_bindings
    tasks, events = semester(count)
    rules = rule_bindings(random.Random(1), TEN_RULES)

    def run(n):
        out = mcts_scheduler.optimize(tasks, events, config(seed=n), rules=rules)
        run.iterations.append(out.iterations)
    run.iterations = []
    return run


def rescue(count):
    import crisis_recovery
    import mcts_scheduler
    from support.weeks import rule_bindings
    tasks, events = semester(count)
    rules = rule_bindings(random.Random(1), TEN_RULES)
    optimize = mcts_scheduler.optimize

    def counted(*args, **options):
        out = optimize(*args, **options)
        run.iterations[-1] += out.iterations
        return out

    def run(n):
        run.iterations.append(0)
        crisis_recovery.propose(tasks, events, config(horizon_days=7, seed=n), rules=rules)
    run.iterations = []
    mcts_scheduler.optimize = counted
    return run


WORK = {      # name: (how to make it, samples, GO_ENGINE_TIMEOUT_MS)
    "1,000 rule evaluations": (rule_check, 200, "200"),
    "500 tasks, 14 days, 3 schedules": (lambda: schedule(500, 3), 20, "60000"),
    "60 tasks, 14 days, 30 schedules": (lambda: schedule(60, 30), 6, "60000"),
    "Rebalance, app limits": (lambda: rebalance(60), 20, "200"),
    "Rescue My Week, app limits": (lambda: rescue(60), 5, "200"),
}


def peak_rss(pid="self"):
    with open(f"/proc/{pid}/status") as f:
        return int(re.search(r"VmHWM:\s+(\d+)", f.read())[1]) / 1024


def worker(scale):
    import logging
    logging.basicConfig()             # a fallback to Python would show up here
    result = {"work": {}}
    for name, (make, samples, timeout) in WORK.items():
        os.environ["GO_ENGINE_TIMEOUT_MS"] = timeout
        run, times, digest = make(), [], hashlib.sha256()
        for n in range(-1, max(3, round(samples * scale))):
            started = perf_counter()
            out = run(n)
            if n >= 0:                # the first one warms up
                times.append((perf_counter() - started) * 1000)
            digest.update(repr(out).encode())
        result["work"][name] = {"times": times, "digest": digest.hexdigest(), "iterations": getattr(run, "iterations", [])[1:]}
    result["rss"] = peak_rss()
    print(json.dumps(result))


def percentile(times, p):
    times = sorted(times)
    return times[min(len(times) - 1, round(p / 100 * (len(times) - 1)))]


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("engine", nargs="?", help="the built sidecar")
    parser.add_argument("--scale", type=float, default=1, help="more or fewer samples")
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker:
        return worker(args.scale)

    def side(**env):
        out = subprocess.run([sys.executable, __file__, "--worker", "--scale", str(args.scale)], env={**os.environ, **env}, stdout=subprocess.PIPE, check=True)
        return json.loads(out.stdout)
    python = side(USE_GO_ENGINE="0")
    with tempfile.TemporaryDirectory() as folder:
        url = f"unix://{folder}/engine.sock"
        engine = subprocess.Popen([args.engine, "-listen", url], env={"GOMAXPROCS": "1", "GOMEMLIMIT": "64MiB", **os.environ}, stderr=subprocess.PIPE, text=True)
        engine.stderr.readline()      # "listening"
        try:
            go = side(USE_GO_ENGINE="1", GO_ENGINE_URL=url)
            engine_rss = peak_rss(engine.pid)
        finally:
            engine.terminate()
            engine.communicate()

    print("| | | p50 | p95 | p99 | faster (p50) |\n|---|---|--:|--:|--:|--:|")
    for name in WORK:
        ours, theirs = python["work"][name], go["work"][name]
        if "app limits" not in name and ours["digest"] != theirs["digest"]:
            sys.exit(f"{name}: the results differ")
        speedup = percentile(ours["times"], 50) / percentile(theirs["times"], 50)
        for label, x in (("Python", ours), ("Go", theirs)):
            note = f", {sum(x['iterations']) // len(x['iterations'])} schedules tried" if x["iterations"] else ""
            print(f"| {name if x is ours else ''} | {label}{note} | " + " | ".join(f"{percentile(x['times'], p):,.1f} ms" for p in (50, 95, 99))
                  + f" | {f'{speedup:.1f}x' if x is theirs else ''} |")
    print(f"\nPeak memory: {python['rss']:.0f} MB for the process that does it all in Python; {go['rss']:.0f} MB for the one that asks the sidecar, "
          f"and {engine_rss:.0f} MB for the sidecar.")


if __name__ == "__main__":
    main()

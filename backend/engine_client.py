"""Client for the optional Go sidecar (``engine-go/``).

The sidecar does the CPU-bound work, searching schedules and checking rules, in a fraction of the
time Python needs on half a processor. It is an accelerator, never a dependency: when it is switched
off, unreachable, slow, of another version or simply wrong, every function here returns None and the
caller computes the same answer itself.

Environment:

* ``USE_GO_ENGINE``: 1 to ask the sidecar (default 0)
* ``GO_ENGINE_URL``: ``http://127.0.0.1:8088`` (default) or ``unix:///path/to/engine.sock``
* ``GO_ENGINE_TIMEOUT_MS``: how long a request may take altogether (default 200)
* ``GO_ENGINE_TOKEN``: the shared secret, when the sidecar was started with one
"""
import json
import logging
import os
import socket
import threading
from http.client import HTTPConnection, HTTPException
from time import monotonic
from urllib.parse import urlsplit

from lisp_engine import ENGINE_VERSION

logger = logging.getLogger("syllabix.engine_client")

DEFAULT_URL = "http://127.0.0.1:8088"
DEFAULT_TIMEOUT_MS = 200
SEARCH_SHARE = 0.6         # of the timeout; the rest is for the way there and back
MAX_SEARCH_MS = 10_000     # the sidecar accepts no more
PAUSE_SECONDS = 5.0        # after a failure, don't make every request wait for the next one
_local = threading.local()
_paused_until = 0.0


def enabled():
    return os.environ.get("USE_GO_ENGINE", "").strip().lower() in {"1", "true", "yes", "on"}


def _timeout_ms():
    try:
        return max(10, int(os.environ.get("GO_ENGINE_TIMEOUT_MS") or DEFAULT_TIMEOUT_MS))
    except ValueError:
        return DEFAULT_TIMEOUT_MS


# ---------------------------------------------------------------------------
# Transport
# ---------------------------------------------------------------------------

class _UnixConnection(HTTPConnection):
    def __init__(self, path, timeout):
        super().__init__("localhost", timeout=timeout)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


def _open(url, timeout):
    parts = urlsplit(url)
    if parts.scheme == "unix":
        return _UnixConnection(parts.path, timeout)
    return HTTPConnection(parts.hostname, parts.port or 80, timeout=timeout)


def _exchange(url, path, body, headers, deadline):
    """One request over this thread's kept connection; reconnects once when that had gone stale."""
    kept = getattr(_local, "connection", None)
    if kept is not None and _local.url != url:
        kept.close()
        kept = None
    while True:
        conn = kept or _open(url, max(0.001, deadline - monotonic()))
        try:
            if conn.sock is not None:
                conn.sock.settimeout(max(0.001, deadline - monotonic()))
            conn.request("POST", path, body, headers)
            conn.sock.settimeout(max(0.001, deadline - monotonic()))
            response = conn.getresponse()
            data = response.read()
        except BaseException as exc:
            conn.close()
            _local.connection = None
            if kept is not None and isinstance(exc, (ConnectionError, HTTPException)):
                kept = None         # closed by the other side while idle, e.g. after a restart
                continue
            raise
        _local.connection, _local.url = conn, url
        return response.status, data


def _post(path, payload):
    """The sidecar's reply as a dict, or None (logged) when there is none to rely on."""
    global _paused_until
    if monotonic() < _paused_until:
        return None
    url = (os.environ.get("GO_ENGINE_URL") or DEFAULT_URL).strip()
    headers = {"Content-Type": "application/json"}
    token = os.environ.get("GO_ENGINE_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        body = json.dumps(payload, allow_nan=False, separators=(",", ":"))
        status, data = _exchange(url, path, body, headers, monotonic() + _timeout_ms() / 1000)
        reply = json.loads(data)
        if status != 200:
            logger.warning("Go engine refused %s (%s %s); using Python", path, status, reply["error"]["message"][:300])
            return None
        if reply["lisp_engine"] != ENGINE_VERSION:
            raise ValueError(f"rule engine {reply['lisp_engine']!r}, expected {ENGINE_VERSION!r}")
        return reply
    except (OSError, HTTPException, ValueError, KeyError, TypeError) as exc:
        _paused_until = monotonic() + PAUSE_SECONDS
        logger.warning("Go engine failed on %s (%s: %s); using Python", path, type(exc).__name__, exc)
        return None


# ---------------------------------------------------------------------------
# Schedules
# ---------------------------------------------------------------------------

def _rule_event(e):
    return {"title": e.title, "start": e.start, "end": e.end, "all_day": e.all_day, "busy": e.busy, "visible": e.visible}


def _profile(p):
    return {"global_log": p.global_log, "course_log": p.course_log, "size_log": p.size_log, "energy": p.energy}


def _problem_request(problem, existing):
    """``mcts_scheduler``'s problem in the sidecar's terms: minutes from local midnight of day 0."""
    cfg, policy = problem.cfg, problem.policy
    return {
        "tasks": [{"id": t.id, "title": t.title, "course": t.course, "minutes": sum(t.chunks), "deadline": t.deadline,
                   "release": t.release, "priority": t.priority, "difficulty": t.difficulty, "depends_on": t.deps,
                   "estimate": t.estimate or 0} for t in problem.tasks.values()],
        "busy": problem.busy,
        "existing": existing,
        "events": [_rule_event(e) for e in problem.rule_events],
        "rules": [{"name": b.name, "priority": b.priority, "code": b.rule.source}
                  for b in (policy.by_name.values() if policy else ())],
        "config": {
            "day0": problem.day0.isoformat(), "now": problem.now_abs, "horizon_days": cfg.horizon_days,
            "work_start": cfg.work_start, "work_end": cfg.work_end, "work_days": cfg.work_days,
            "peak_start": cfg.peak_start, "peak_end": cfg.peak_end, "buffer_minutes": cfg.buffer_minutes,
            "block_minutes": cfg.block_minutes, "max_daily_minutes": cfg.max_daily_minutes, "slot_minutes": cfg.slot_minutes,
            "lead_minutes": cfg.lead_minutes, "iterations": cfg.iterations,
            "time_budget_ms": min(cfg.time_budget_ms, int(SEARCH_SHARE * _timeout_ms()), MAX_SEARCH_MS), "seed": cfg.seed,
            "churn_horizon_hours": cfg.churn_horizon_hours, "exploration": cfg.exploration,
            "max_branching_tasks": cfg.max_branching_tasks, "profiles": cfg.profiles, "velocity_cv": cfg.velocity_cv,
            "energy_curve": cfg.energy_curve, "priority_first": cfg.priority_first,
            "user_profile": _profile(policy.profile) if policy else None,
        },
    }


class _Answers:
    """Stands in for ``SymbolicPolicy`` when a plan is described: what the rules said about it, as
    reported by the sidecar."""

    def __init__(self, policy, report, plan, state):
        self.policy, self.report, self.soft = policy, report, policy.soft
        self.notes, self.rule_score = {}, float(plan.get("rule_score", 0))
        for n in plan.get("notes", ()):
            tid, _i, start, end = state.placements[n["block"]]
            self.notes.setdefault((tid, start, end), []).append(
                {"rule": n["rule"], "delta": float(n["delta"]), "message": n["message"]})

    def block_notes(self, _state):
        return self.notes

    def soft_total(self, _state):
        return self.rule_score

    def summary(self, describe_slot):
        policy, report = self.policy, self.report
        broken = {x["rule"]: x["error"] for x in report["disabled"]}
        return {
            "rules": policy.describe_rules(broken),
            "evaluations": report["evaluations"],
            "pruned_candidates": report["pruned_candidates"],
            "trace": [{"rule": x["rule"], "kind": "hard", "task_id": x["task_id"], "task": policy.tasks[x["task_id"]].title,
                       "example_slot": describe_slot(x["example_start"]), "pruned_candidates": x["pruned_candidates"],
                       "message": x["message"]} for x in report["trace"]],
            "errors": [{"rule": k, "error": v} for k, v in broken.items()],
        }


def accept(problem, reply):
    """The reply as the search's results: ``(profile, state, reward, components, iterations)`` for every
    plan. Each plan is rebuilt here block by block, so one that breaks a constraint is noticed (None)."""
    if not reply:
        return None
    try:
        solved = []
        for plan in reply["plans"]:
            state = problem.rebuild(plan["blocks"])
            answers = _Answers(problem.policy, reply["rules"], plan, state) if problem.policy else None
            components = {name: float(value) for name, value in plan["components"].items()}      # 1 -> 1.0
            solved.append((answers, (plan["profile"], state, float(plan["reward"]), components, plan["iterations"])))
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        logger.error("Go engine returned an invalid plan (%s: %s); using Python", type(exc).__name__, exc)
        return None

    def results():
        for answers, result in solved:
            if answers:
                problem.policy = answers
            yield result
    return results()


def search(problem, existing):
    """Search a plan for every profile of ``problem.cfg``; see :func:`accept` for the result."""
    if not enabled():
        return None
    return accept(problem, _post("/v1/schedule/mcts", _problem_request(problem, existing)))


def rescue(problem, existing, sustainable_minutes):
    """The three Rescue plans in one go: a reply for :func:`accept` under each plan's key."""
    reply = _post("/v1/schedule/rescue", dict(_problem_request(problem, existing), sustainable_minutes=sustainable_minutes))
    return {plan["key"]: {"plans": [plan], "rules": plan.get("rules")} for plan in reply["plans"]} if reply else {}


# ---------------------------------------------------------------------------
# Rules
# ---------------------------------------------------------------------------

def check_rules(bindings, tasks, values, events, horizon_days, limit):
    """Every rule against every task at every slot. ``values`` holds the rule inputs of each slot (their
    task is ignored). Returns the sidecar's reply, with one finding per task and rule in that order, or None."""
    if not enabled() or not tasks or not values:
        return None
    _task, _slot, _state, _prev, prefs, now, profile = values[0]
    return _post("/v1/lisp/evaluate", {
        "rules": [b.rule.source for b in bindings],
        "tasks": [{"id": t.id, "title": t.title, "course": t.course, "priority": t.priority, "difficulty": t.difficulty,
                   "duration": t.duration, "deadline": t.deadline, "estimate": t.estimate or 0, "depends_on": t.deps}
                  for t in tasks],
        "slots": [{"start": s.start, "end": s.end, "weekday": s.weekday, "load_today": s.load_today, "date": s.date}
                  for _t, s, *_rest in values],
        "events": [_rule_event(e) for e in events],
        "prefs": {"work_start": prefs.work_start, "work_end": prefs.work_end, "peak_start": prefs.peak_start,
                  "peak_end": prefs.peak_end, "max_daily_minutes": prefs.max_daily, "block_minutes": prefs.block_minutes},
        "now": now.abs, "profile": _profile(profile), "horizon_days": horizon_days, "max_evaluations": limit,
    })

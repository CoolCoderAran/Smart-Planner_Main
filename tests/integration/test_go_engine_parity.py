"""The Go sidecar (engine-go/) held against the Python engine, which is the reference: the same
inputs, random and awkward ones, go through both, and everything has to come out the same: values,
error codes and messages, cost, rule verdicts and explanations, complete rebalance and Rescue payloads.
Then what happens around it: malformed requests, a sidecar that is down, slow, outdated or wrong.

The random inputs are the same on every run (tests/support/lisp_programs.py, weeks.py)."""
import json
import random
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import config
import crisis_recovery
import energy
import engine_client
import lisp_engine
import mcts_scheduler
import symbolic_policy
from lisp_engine import LispError, compile_program, validate_program
from support.lisp_programs import programs, random_rule
from support.plans import validate_plan
from support.rule_answers import ACCESSOR_RULES, BAD_RULES, CORNER_CASES, all_the_time_it_needs, findings, outcome, problem_of, world
from support.samples import MONDAY_8AM, binding, crunch_week, scheduler_config
from support.samples import RULES as SAMPLE_RULES
from support.sidecar import Sidecar, request
from support.weeks import RULES, random_week

DAY = 1440


@pytest.fixture(scope="session")
def sidecar(engine_binary, tmp_path_factory):
    """One engine for all tests, on a Unix socket."""
    running = Sidecar(engine_binary, f"unix://{tmp_path_factory.mktemp('run')}/engine.sock")
    yield running
    code, log = running.stop()
    assert code == 0 and "panic" not in log, log


@pytest.fixture
def patient(monkeypatch):
    """Take the wall clock out of the comparison: Python gets all the time it needs."""
    monkeypatch.setattr(symbolic_policy, "MIN_RUN_SECONDS", 3600)
    monkeypatch.setattr(engine_client, "_paused_until", 0.0)
    monkeypatch.setenv("GO_ENGINE_TIMEOUT_MS", "60000")
    with all_the_time_it_needs():
        yield


@pytest.fixture
def both(sidecar, patient, monkeypatch):
    """``both(f)`` -> ``(Python's result, Go's result)`` of the same call, making sure Go had a part in it."""
    replies = []
    post = engine_client._post

    def spy(path, payload):
        replies.append(post(path, payload))
        return replies[-1]
    monkeypatch.setattr(engine_client, "_post", spy)
    monkeypatch.setenv("GO_ENGINE_URL", sidecar.url)

    def run(call):
        monkeypatch.setenv("USE_GO_ENGINE", "0")
        want = call()
        assert not replies
        monkeypatch.setenv("USE_GO_ENGINE", "1")
        got = call()
        assert replies and None not in replies, "the sidecar did not answer"
        run.replies = list(replies)
        replies.clear()
        return want, got
    return run


@pytest.fixture
def ask(sidecar, patient, monkeypatch):
    """``ask(path, payload)`` -> the sidecar's reply."""
    monkeypatch.setenv("GO_ENGINE_URL", sidecar.url)

    def run(path, payload):
        reply = engine_client._post(path, payload)
        assert reply is not None, f"the sidecar refused {json.dumps(payload)[:2000]}"
        return reply
    return run


# --------------------------------------------------------------------------- Lisp
@pytest.mark.parametrize("sources", [CORNER_CASES, programs(0, 4000)], ids=["corner-cases", "random"])
def test_programs_have_the_same_value_error_and_cost(ask, sources):
    got = ask("/v1/lisp/evaluate", {"programs": sources})["programs"]
    want = [outcome(source) for source in sources]
    assert [(s, g) for s, g, w in zip(sources, got, want) if g != w] == [(s, w) for s, g, w in zip(sources, got, want) if g != w]
    codes = {w["error"]["code"] for w in want if "error" in w}
    assert {"SYNTAX_ERROR", "COMPILE_ERROR", "FORBIDDEN_SYMBOL", "RUNTIME_ERROR", "DEPTH_LIMIT"} <= codes       # the input is worth something
    assert sum("error" not in w for w in want) > len(sources) / 3


@pytest.mark.parametrize("sources", [[*RULES.values(), *SAMPLE_RULES.values()], [*BAD_RULES, *ACCESSOR_RULES], programs(0, 1500, random_rule)],
                         ids=["real", "malformed", "random"])
def test_rules_are_accepted_judged_and_explained_alike(ask, sources):
    seen = {"valid": 0, "blocked": 0, "scored": 0, "broken": 0}
    for i, source in enumerate(sources):
        try:
            want = {"valid": True, "rule": validate_program(source).describe()}
        except LispError as exc:
            want = {"valid": False, "error": problem_of(exc)}
        got = ask("/v1/lisp/validate", {"code": source})
        assert got == dict(want, lisp_engine=lisp_engine.ENGINE_VERSION), source
        seen["valid"] += want["valid"]
        try:
            rule = compile_program(source)
        except LispError:
            continue
        w = world(random.Random(f"world {i}"))          # also rules that validation refuses: they may break here
        want = findings(rule, w)
        assert ask("/v1/lisp/evaluate", dict(w, rules=[source], verdicts=True))["findings"] == want, source
        seen["blocked"] += sum(f["blocked"] for f in want)
        seen["broken"] += sum("error" in f for f in want)
        seen["scored"] += sum(any(f.get("scores", ())) for f in want)
    if len(sources) > 1000:
        assert all(n > 100 for n in seen.values()), seen           # the input is worth something


# --------------------------------------------------------------------------- schedules
def plain(result):
    out = result.to_dict()
    del out["elapsed_ms"]
    return json.loads(json.dumps(out))


def check_plan(option, week):
    """No overlaps, nothing in busy or past time, prerequisites first, hard rules kept."""
    tasks, events, cfg, _existing, rules = week
    assert validate_plan(option, tasks, events, cfg) == []
    by_time = sorted(option["blocks"], key=lambda b: b["start_utc"])
    assert all(a["end_utc"] < b["start_utc"] for a, b in zip(by_time, by_time[1:]))         # with a break in between
    problem, *_rest = mcts_scheduler.build_problem(tasks, events, cfg, rules)
    state = problem.initial_state()
    for tid, start, end in to_minutes(option, cfg, problem.day0):
        assert tid in state.avail and start >= problem.ready_time(state, tid)
        day = start // DAY
        idx = next(i for i, (a, b) in enumerate(state.free[day]) if a <= start and end <= b)
        problem.commit(state, tid, day, idx, start, end)
    assert all(load <= cfg.max_daily_minutes for load in state.load)


def to_minutes(option, cfg, day0):
    from datetime import datetime
    blocks = [(b["task_id"], *(mcts_scheduler._to_abs(datetime.fromisoformat(b[k]), cfg, day0) for k in ("start", "end"))) for b in option["blocks"]]
    return sorted(blocks, key=lambda b: b[1])


@pytest.mark.parametrize("first", range(0, 60, 10))
def test_a_rebalance_is_the_same_to_the_last_digit(both, first):
    """Blocks, rewards, warnings, rule traces and counts, for weeks with DST switches, impossible
    deadlines, missing prerequisites and rules that contradict each other or break half-way."""
    for seed in range(first, first + 10):
        week = random_week(seed)
        tasks, events, cfg, existing, rules = week
        want, got = both(lambda: plain(mcts_scheduler.optimize(tasks, events, cfg, existing, rules)))
        assert got == want, f"week {seed}"
        for option in got["options"]:
            check_plan(option, week)


def test_hard_rules_hold_at_every_step_of_a_go_plan(ask):
    checked = 0
    for seed in range(40):
        tasks, events, cfg, existing, _rules = random_week(seed, iterations=30)
        rules = [binding(SAMPLE_RULES[name], rid=i) for i, name in enumerate(("no_late_math", "exam_recovery", "no_early_anything"))]
        problem, *_rest = mcts_scheduler.build_problem(tasks, events, cfg, rules)
        reply = ask("/v1/schedule/mcts", engine_client._problem_request(problem, []))
        for plan in reply["plans"]:
            state = problem.initial_state()
            for tid, start, end in plan["blocks"]:
                assert problem.policy.allows(state, tid, start, end)
                idx = next(i for i, (a, b) in enumerate(state.free[start // DAY]) if a <= start and end <= b)
                problem.commit(state, tid, start // DAY, idx, start, end)
                checked += 1
    assert checked > 500


def test_tasks_that_wait_for_each_other_are_reported_and_left_out(both):
    spec = mcts_scheduler.TaskSpec
    tasks = [spec(1, "Free", 60), spec(2, "Chicken", 60, depends_on=(3,)), spec(3, "Egg", 60, depends_on=(2,)), spec(4, "Omelette", 60, depends_on=(3, 1)),
             spec(5, "Self", 60, depends_on=(5,)), spec(6, "After free", 60, depends_on=(1,))]
    want, got = both(lambda: plain(mcts_scheduler.optimize(tasks, [], scheduler_config(MONDAY_8AM))))
    assert got == want
    assert {b["task_id"] for b in got["options"][0]["blocks"]} == {1, 6}
    assert [u["task_id"] for u in got["options"][0]["unscheduled"]] == [2, 3, 4, 5]
    assert both.replies[0]["cycles"] == [[2, 3], [5]]


# --------------------------------------------------------------------------- Rescue my week
@pytest.mark.parametrize("seed", range(-1, 14))
def test_rescue_proposes_the_same_three_plans(both, monkeypatch, seed):
    monkeypatch.setattr(crisis_recovery, "RESCUE_ITERATIONS", 40)
    monkeypatch.setattr(crisis_recovery, "RESCUE_BUDGET_MS", 60_000)
    if seed < 0:
        tasks, events = crunch_week(MONDAY_8AM)
        cfg, rules = scheduler_config(MONDAY_8AM, horizon_days=7), [binding(SAMPLE_RULES["no_late_math"]), binding(SAMPLE_RULES["fewer_switches"], rid=2)]
        existing = [(1, MONDAY_8AM.replace(hour=16), MONDAY_8AM.replace(hour=16, minute=50)), (99, MONDAY_8AM.replace(hour=18), MONDAY_8AM.replace(hour=19))]
    else:
        tasks, events, cfg, existing, rules = random_week(seed)
    sustainable = [None, 150][seed % 2]
    want, got = both(lambda: crisis_recovery.propose(tasks, events, cfg, existing, rules, sustainable))
    assert json.loads(json.dumps(got)) == json.loads(json.dumps(want))
    (reply,) = both.replies                    # one request for all three
    assert [p["key"] for p in reply["plans"]] == [p["key"] for p in want] == ["minimal_churn", "protected", "sprint"]
    for ours, theirs in zip(want, reply["plans"]):
        assert theirs["label"] == ours["label"] and theirs["metrics"] == ours["metrics"] and theirs["pareto_optimal"] == ours["pareto_optimal"]
        assert theirs["deferred"] == [{"task_id": d["task_id"], "minutes": d["minutes"]} for d in ours["deferred"]]
        assert sorted(theirs["overridden_rules"]) == sorted(ours["overridden_rules"])


# --------------------------------------------------------------------------- today by energy
@pytest.mark.parametrize("seed", [38, 59, 72, 102, 133, 157, 178, 210, 238])        # weeks in which every level changes something
def test_a_day_follows_the_students_energy_alike(both, seed):
    tasks, events, cfg, existing, rules = random_week(seed, iterations=30)
    blocks = [energy.Block(task, start, end, i) for i, (task, start, end) in enumerate(existing, 1) if cfg.now <= start < end]
    want, got = both(lambda: [energy.replan(level, tasks, events, blocks, cfg, rules) for level in ("low", "high")])
    assert got == want and all(day.changes for day in want)


# --------------------------------------------------------------------------- proof traces
def test_every_block_comes_with_a_proof_of_its_slot(ask):
    waits, strategies = set(), set()
    for seed in range(40):
        profile = "rescue_minimal_churn" if seed % 2 else "recommended"
        tasks, events, cfg, existing, rules = random_week(seed, profiles=(profile,), iterations=60)
        problem, day0, now_abs, _warnings = mcts_scheduler.build_problem(tasks, events, cfg, rules)
        blocks = [(tid, mcts_scheduler._to_abs(s, cfg, day0), mcts_scheduler._to_abs(e, cfg, day0)) for tid, s, e in existing]
        reply = ask("/v1/schedule/mcts", dict(engine_client._problem_request(problem, blocks), explain=True))
        plan, broken = reply["plans"][0], {x["rule"] for x in (reply.get("rules") or {"disabled": []})["disabled"]}
        state = problem.initial_state()
        assert len(plan.get("trace", [])) == len(plan["blocks"])
        final_load = [0] * cfg.horizon_days
        for _tid, start, end in plan["blocks"]:
            final_load[start // DAY] += end - start
        for (tid, start, end), step in zip(plan["blocks"], plan.get("trace", [])):
            t = problem.tasks[tid]
            assert (step["task_id"], step["start"], step["end"]) == (tid, start, end)
            assert (step["chunk"], step["chunks"]) == (state.progress[tid] + 1, len(t.chunks))
            assert step["ready_at"] == problem.ready_time(state, tid) <= start              # nothing it waits for is still open
            assert step.get("slack_minutes") == (None if t.deadline is None else t.deadline - end)
            if step["waits_for"] == "prerequisite":
                assert step["after"] in t.deps and state.last_end[step["after"]] == step["ready_at"]
            assert step["day_load"] == final_load[start // DAY] <= cfg.max_daily_minutes
            assert step["allowed_by"] == [b.name for b in (problem.policy.hard if rules else ()) if b.name not in broken]
            if step["strategy"] == "kept":
                assert (tid, start, end) in blocks
            assert step["why"][0].isupper() and step["why"].endswith(".") and f"{step['day_load']} of {cfg.max_daily_minutes} min" in step["why"]
            waits.add(step["waits_for"])
            strategies.add(step["strategy"])
            idx = next(i for i, (a, b) in enumerate(state.free[start // DAY]) if a <= start and end <= b)
            problem.commit(state, tid, start // DAY, idx, start, end)
    assert waits == {"now", "release", "prerequisite", "previous block"}
    assert strategies == {"earliest", "peak", "balanced", "rules", "kept"}


# --------------------------------------------------------------------------- through the app
def test_the_planner_shows_the_same_rule_findings(both, client, seed):
    uid = client.user_id
    ids = [seed.task(uid, title, subject=subject, estimated_minutes=minutes, priority=priority)
           for title, subject, minutes, priority in (("Problem set", "Math", 90, 1), ("Essay", "History", 120, 2), ("Exam review", "Chem", 60, 3))]
    for source in (*SAMPLE_RULES.values(), RULES["breaks-hard"].replace("Exam review", "Essay")):
        r = client.post("/api/rules", json={"lisp_code": source, "is_active": True})
        assert r.status_code in (200, 201), r.get_json()
    want, got = both(lambda: client.get("/planner/insights/rules").get_json())
    assert got == want and set(got["tasks"]) == {str(i) for i in ids} and got["partial"] is False
    kinds = {key for found in got["tasks"].values() for f in found for key in f}
    assert {"blocked", "delta_min", "error"} <= kinds
    want, got = both(lambda: client.get(f"/planner/task/{ids[0]}/details").get_json()["rules"])
    assert got == want and got


def test_rebalance_and_rescue_over_http_use_the_sidecar(both, client, seed):
    for i in range(6):
        seed.task(client.user_id, f"Task {i}", subject="Math", estimated_minutes=90, priority=1 + i % 3)
    for path, key in (("/api/intelligence/rebalance", "options"), ("/api/rescue/propose", "plans")):
        want, got = both(lambda: client.post(path, json={}).get_json())
        assert got["success"] and len(got[key]) and got.keys() == want.keys()


# --------------------------------------------------------------------------- when things go wrong
def small_week():
    tasks, events = crunch_week(MONDAY_8AM)
    return lambda: plain(mcts_scheduler.optimize(tasks, events, scheduler_config(MONDAY_8AM, iterations=60, time_budget_ms=60_000)))


class Impostor:
    """An HTTP server that answers every request with what ``reply(body)`` returns."""

    def __init__(self, reply):
        self.requests = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):
                outer.requests += 1
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                status, data = reply(body)
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *_args):
                pass
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads, self.server.block_on_close = True, False        # connections are kept open
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.thread = threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True)
        self.thread.start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(10)


@pytest.fixture
def fallback(patient, monkeypatch, caplog):
    """``fallback(url)``: a rebalance against that sidecar has to give Python's own result, and say why."""
    def run(url, **env):
        call = small_week()
        monkeypatch.setenv("USE_GO_ENGINE", "0")
        want = call()
        monkeypatch.setenv("USE_GO_ENGINE", "1")
        monkeypatch.setenv("GO_ENGINE_URL", url)
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        caplog.clear()
        assert call() == want
        return [r.getMessage() for r in caplog.records if r.name == "syllabix.engine_client"]
    return run


def test_a_sidecar_that_is_down_is_left_alone_for_a_while(fallback, monkeypatch):
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{free.getsockname()[1]}"       # bound, but nobody listens
        (message,) = fallback(url)
        assert "using Python" in message and "refused" in message.lower()
        assert engine_client._paused_until > 0
        monkeypatch.setattr(engine_client, "_exchange", None)   # would fail loudly if it were asked again
        assert fallback(url) == []


def test_a_missing_socket_or_nonsense_url_falls_back(fallback, tmp_path, monkeypatch):
    for url in (f"unix://{tmp_path}/nobody.sock", "http://127.0.0.1:notaport", "nonsense"):
        monkeypatch.setattr(engine_client, "_paused_until", 0.0)
        assert "using Python" in fallback(url)[0]


@pytest.mark.parametrize("reply, reason", [
    ((200, b"<html>"), "using Python"),
    ((200, b"[]"), "using Python"),
    ((200, b'{"lisp_engine": "0", "plans": []}'), "expected '1'"),
    ((500, b'{"error": {"code": "INTERNAL", "message": "boom"}}'), "500 boom"),
    ((502, b"Bad gateway"), "using Python"),
    ((200, b'{"lisp_engine": "1", "plans": [{"profile": "recommended", "reward": 1}]}'), "invalid plan"),
], ids=["html", "wrong-type", "other-version", "error", "proxy-error", "incomplete-plan"])
def test_a_useless_answer_falls_back(fallback, reply, reason):
    server = Impostor(lambda _body: reply)
    try:
        (message,) = fallback(server.url)
        assert reason in message and server.requests == 1
    finally:
        server.stop()


@pytest.mark.parametrize("blocks", [
    [[1, 0, 50]], [[1, 600, 650]], [[1, 960, 1000]], [[2, 960, 1010]], [[1, 960, 1010], [1, 1000, 1050]], [[77, 960, 1010]], [[1, 99999, 100049]],
    [[1, 960, 1010], [1, 1035, 1085], [1, 1110, 1160], [1, 1185, 1235], [1, 1260, 1310]],
], ids=["past", "during-a-lecture", "too-short", "before-its-prerequisite", "overlap", "unknown-task", "beyond-the-horizon", "too-much-for-a-day"])
def test_a_plan_that_breaks_a_constraint_is_never_shown(fallback, blocks):
    plan = {"profile": "recommended", "reward": 1, "components": {}, "iterations": 1, "blocks": blocks}
    server = Impostor(lambda _body: (200, json.dumps({"lisp_engine": "1", "plans": [plan]}).encode()))
    try:
        (message,) = fallback(server.url)
        assert "invalid plan" in message
    finally:
        server.stop()


def test_a_bug_in_the_client_does_not_reach_the_student(fallback, sidecar, client, monkeypatch, caplog):
    monkeypatch.setattr(engine_client, "_problem_request", None)      # "NoneType" object is not callable
    assert fallback(sidecar.url) == ["Go engine client failed; using Python"]
    tasks, events = crunch_week(MONDAY_8AM)
    assert len(crisis_recovery.propose(tasks, events, scheduler_config(MONDAY_8AM, horizon_days=7, iterations=20))) == 3
    client.post("/planner/add", json={"title": "Problem set", "subject": "Math"})
    client.post("/api/rules", json={"lisp_code": SAMPLE_RULES["no_late_math"], "is_active": True})
    caplog.clear()
    monkeypatch.setattr(engine_client, "check_rules", engine_client._or_python(lambda *_args: 1 / 0))
    assert len(client.get("/planner/insights/rules").get_json()["tasks"]) == 1
    assert [r.getMessage() for r in caplog.records if r.name == "syllabix.engine_client"] == ["Go engine client failed; using Python"]


@pytest.mark.parametrize("setting, milliseconds", [("", 200), ("350", 350), ("soon", 200), ("0", 10), ("-5", 10)])
def test_a_senseless_timeout_is_not_taken_literally(monkeypatch, setting, milliseconds):
    monkeypatch.setenv("GO_ENGINE_TIMEOUT_MS", setting)
    assert config.go_engine_timeout_ms() == milliseconds


def test_a_slow_sidecar_is_given_up_after_the_timeout(fallback):
    release = threading.Event()

    def stall(_body):
        release.wait(30)
        return 200, b"{}"
    server = Impostor(stall)
    try:
        (message,) = fallback(server.url, GO_ENGINE_TIMEOUT_MS="50")
        assert "timed out" in message
    finally:
        release.set()
        server.stop()


def test_a_restarted_sidecar_is_found_again(engine_binary, tmp_path, patient, monkeypatch):
    """The kept connection dies with the old process; the next request opens a new one."""
    url = f"unix://{tmp_path}/engine.sock"
    monkeypatch.setenv("GO_ENGINE_URL", url)
    for _round in range(2):
        running = Sidecar(engine_binary, url)
        try:
            assert engine_client._post("/v1/lisp/validate", {"code": SAMPLE_RULES["no_late_math"]})["valid"] is True
        finally:
            assert running.stop()[0] == 0


def test_threads_share_a_sidecar_without_mixing_up_answers(ask, at_once):
    sources = [f"(* {n} 1000)" for n in range(12)]
    replies = at_once(*(lambda s=s: ask("/v1/lisp/evaluate", {"programs": [s] * 50})["programs"] for s in sources))
    assert [{p["value"] for p in reply} for reply in replies] == [{str(n * 1000)} for n in range(12)]


@pytest.fixture(scope="module")
def tcp(engine_binary):
    running = Sidecar(engine_binary, "http://127.0.0.1:0", GO_ENGINE_TOKEN="s3cret-token")
    yield running
    running.stop()


AUTH = {"Authorization": "Bearer s3cret-token"}


def test_the_shared_secret_is_required(tcp, patient, monkeypatch):
    assert request(tcp.address, "GET", "/healthz") == (200, {"status": "ok", "version": "dev", "lisp_engine": "1", "ai_stream": False})
    for headers in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": "s3cret-token"}):
        status, reply = request(tcp.address, "POST", "/v1/lisp/validate", {"code": "1"}, **headers)
        assert status == 401 and "s3cret" not in json.dumps(reply)
    monkeypatch.setenv("GO_ENGINE_URL", f"http://{tcp.address}")
    monkeypatch.setenv("GO_ENGINE_TOKEN", "s3cret-token")
    assert engine_client._post("/v1/lisp/evaluate", {"programs": ["(+ 1 1)"]})["programs"][0]["value"] == "2"
    monkeypatch.setenv("GO_ENGINE_TOKEN", "old-token")
    assert engine_client._post("/v1/lisp/evaluate", {"programs": ["(+ 1 1)"]}) is None


@pytest.mark.parametrize("body, status, message", [
    (b"", 400, "EOF"), (b"{", 400, "unexpected EOF"), (b"[]", 400, "cannot unmarshal array"), (b'{"tasks": 5}', 400, "cannot unmarshal number"),
    (b'{"surprise": 1}', 400, 'unknown field "surprise"'), (b"{} {}", 400, "more than one JSON value"), (b'{"config": {"now": 1e999}}', 400, "number 1e999"),
    (b"{}", 422, "horizon_days"), (b'"' + b"x" * (9 << 20) + b'"', 413, "too large"),
])
def test_malformed_requests_get_an_answer_not_a_crash(tcp, body, status, message):
    got, reply = request(tcp.address, "POST", "/v1/schedule/mcts", body, **AUTH)
    assert got == status and message in reply["error"]["message"]


@pytest.mark.parametrize("change, message", [
    ({"slot_minutes": 0}, "slot_minutes"), ({"horizon_days": 9999}, "horizon_days"), ({"iterations": 10**9}, "iterations"), ({"seed": 1.5}, "seed"),
    ({"day0": "tomorrow"}, "day0"), ({"profiles": ["cheat"]}, "cheat"), ({"profiles": []}, "profiles"), ({"energy_curve": [1]}, "energy_curve"),
    ({"work_days": [7]}, "work_days"), ({"buffer_minutes": 0}, "buffer_minutes"), ({"time_budget_ms": 10**7}, "time_budget_ms"), ({"now": -1}, "now"),
])
def test_impossible_settings_are_refused(tcp, change, message):
    tasks, events = crunch_week(MONDAY_8AM)
    problem, *_rest = mcts_scheduler.build_problem(tasks, events, scheduler_config(MONDAY_8AM, iterations=5))
    body = engine_client._problem_request(problem, [])
    assert request(tcp.address, "POST", "/v1/schedule/mcts", body, **AUTH)[0] == 200
    body["config"].update(change)
    status, reply = request(tcp.address, "POST", "/v1/schedule/mcts", body, **AUTH)
    assert status == 422 and message in reply["error"]["message"]


def test_impossible_problems_are_refused(tcp):
    tasks, events = crunch_week(MONDAY_8AM)
    problem, *_rest = mcts_scheduler.build_problem(tasks, events, scheduler_config(MONDAY_8AM, iterations=5))
    good = engine_client._problem_request(problem, [])
    task = good["tasks"][0]
    for change, message in (({"tasks": [task, task]}, "listed twice"), ({"tasks": [dict(task, minutes=10**9)]}, "too much work"), ({"busy": [[500, 400]]}, "busy"),
                            ({"tasks": [dict(task, deadline=1 << 50)]}, "out of range"), ({"tasks": [dict(task, id=i) for i in range(2001)]}, "number of tasks"),
                            ({"rules": [{"name": "x", "priority": 0, "code": "(car"}]}, "missing ')'"),
                            ({"rules": [{"name": "x", "priority": 0, "code": SAMPLE_RULES["anything_goes"]}] * 2}, 'two rules are named "x"')):
        for path in ("/v1/schedule/mcts", "/v1/schedule/rescue"):
            status, reply = request(tcp.address, "POST", path, dict(good, **change), **AUTH)
            assert status == 422 and message in reply["error"]["message"], (path, reply)
    assert request(tcp.address, "GET", "/v1/schedule/mcts", **AUTH)[0] == 405
    assert request(tcp.address, "POST", "/v1/nothing", {}, **AUTH)[0] == 404


@pytest.mark.parametrize("url", ["http://0.0.0.0:0", "http://192.0.2.1:8088", "http://example.com:8088", "https://127.0.0.1:1", "unix://", "8088"])
def test_only_this_machine_may_connect(engine_binary, url):
    with pytest.raises(AssertionError, match="only loopback|expected http|needs a path"):
        Sidecar(engine_binary, url)

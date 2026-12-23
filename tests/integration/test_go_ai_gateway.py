"""Chat replies streamed through the Go gateway (engine-go/internal/proxy) held against the OpenAI SDK.
Both talk to the same stand-in for OpenAI, over real sockets, and a student, the database and OpenAI must
not be able to tell the difference: the same text, final reply, error, stored message, metrics and request.
Then what only the gateway can do wrong: being down, switched off, or gone half-way through a reply."""
import json
import socket
import struct
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx2
import pytest
from openai import APITimeoutError, OpenAI

import ai
import engine_client
import openai_client
from support.fakes import parse_sse
from support.sidecar import Sidecar, request

KEY, TOKEN, QUESTION = "sk-test-very-secret", "s3cret-token", "Plan my week, please"
CHUNK = {"id": "c1", "object": "chat.completion.chunk", "created": 1, "model": "gpt-test-2026"}
TEXT = 'Start with the "essay": 2 h\nThen rest \\o/ — ça va, 🧪👩‍🎓 \u2028 done.'
REPLY = {"message": TEXT, "suggested_actions": ["Break it up", "Break it up", "x" * 300], "proposed_tasks": [
             {"title": "Outline", "subject": "History", "due_date": "2030-01-03", "due_time": "17:00", "estimated_minutes": 45, "priority": 1}],
         "proposed_schedule": [{"task_id": None, "title": "Essay", "date": "2030-01-03", "start_time": "16:00", "end_time": "18:00"}]}


# --------------------------------------------------------------------------- a stand-in for OpenAI
def chunk(finish=None, **delta):
    return {**CHUNK, "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}


def text(content, size=5):
    return [chunk(content=content[i:i + size]) for i in range(0, len(content), size)]


def reply(content, *, size=5, finish="stop", tokens=True):
    return stream(chunk(role="assistant", content="", refusal=None), *text(content, size), chunk(finish),
                  *([{**CHUNK, "choices": [], "usage": {"prompt_tokens": 120, "completion_tokens": 34, "total_tokens": 154}}] if tokens else []), "[DONE]")


def stream(*events):
    """Events are JSON, unless they are text; a function gets the handler."""
    def write(handler):
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream")
        handler.end_headers()
        for event in events:
            if callable(event):
                event(handler)
            else:
                handler.wfile.write(f"data: {event if isinstance(event, str) else json.dumps(event, ensure_ascii=False)}\n\n".encode())
    return write


def refuse(status, body='{"error": {"message": "Bad key sk-test-very-secret", "code": "some_code"}}', retry_after="0.01", should_retry=None):
    def write(handler):
        handler.send_response(status)
        handler.send_header("Content-Length", str(len(body)))
        handler.send_header("Retry-After", retry_after)
        if should_retry:
            handler.send_header("x-should-retry", should_retry)
        handler.end_headers()
        handler.wfile.write(body.encode())
    return write


def hang_up(handler):
    """Break the connection off, unlike a reply that simply ends."""
    handler.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    handler.connection.close()
    raise ConnectionAbortedError


class Upstream:
    """``script`` holds what the next requests get; the last entry repeats."""

    def __init__(self):
        self.script, self.requests, outer = [], [], self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.requests.append({"path": self.path, "key": self.headers["Authorization"], "accept": "json" in self.headers["Accept"], "body": body})
                self.question = body["messages"][-1]["content"].split("\n")[-1] if body["messages"] else None
                write = outer.script.pop(0) if len(outer.script) > 1 else outer.script[0]
                try:
                    write(self)
                except OSError:
                    self.close_connection = True

            def log_message(self, *_args):
                pass
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads, self.server.block_on_close = True, False
        self.url = f"http://127.0.0.1:{self.server.server_port}/v1"
        self.thread = threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True)
        self.thread.start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(10)


@pytest.fixture(scope="module")
def upstream():
    server = Upstream()
    yield server
    server.stop()


@pytest.fixture(scope="module")
def gateway(engine_binary, upstream):
    running = Sidecar(engine_binary, "http://127.0.0.1:0", GO_ENGINE_TOKEN=TOKEN, USE_GO_AI_STREAM="1", OPENAI_API_KEY=KEY, OPENAI_BASE_URL=upstream.url)
    yield running
    code, log = running.stop()
    assert code == 0 and "panic" not in log and "ai stream: " in log, log
    assert not any(secret in log for secret in (KEY, TOKEN, QUESTION, "some_code sk", "essay")), log


@pytest.fixture(autouse=True)
def openai_is(upstream, gateway, monkeypatch):
    """Send both ways of streaming to the stand-in."""
    for name, value in {"OPENAI_API_KEY": KEY, "OPENAI_BASE_URL": upstream.url, "NO_PROXY": "127.0.0.1", "GO_ENGINE_URL": f"http://{gateway.address}",
                        "GO_ENGINE_TOKEN": TOKEN, "GO_ENGINE_TIMEOUT_MS": "10000"}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(engine_client, "_paused_until", 0.0)


@pytest.fixture
def compare(upstream, make_client, sql, monkeypatch):
    """``compare(*script)`` -> what a new student gets to see, sent once by the SDK and once by the gateway, after
    making sure that it is the same. Also the requests that OpenAI got."""
    def chat():
        student = make_client()
        body = student.post("/api/ai/chat/stream", json={"query": QUESTION}).get_data(as_text=True)
        events, thread = [], None
        for name, data in parse_sse(body):
            thread = data.pop("thread_id", thread)
            data = {k: v for k, v in data.items() if k not in ("message_id", "user_message_id")}
            if events and name == events[-1][0] and name in ("delta", "refusal"):
                events[-1][1]["text"] += data["text"]       # where the text is cut doesn't matter
            else:
                events.append((name, data))
        stored = student.get(f"/api/ai/threads/{thread}/messages").get_json()["messages"][-1]
        metrics = sql("SELECT endpoint, status, error_code, model, prompt_tokens, completion_tokens, total_tokens FROM ai_request_metrics WHERE user_id = %s", student.user_id)
        return {"events": events, "stored": {k: v for k, v in stored.items() if k not in ("id", "created_at")}, "metrics": metrics}

    def run(*script):
        seen = []
        for switch in "0", "1":
            monkeypatch.setenv("USE_GO_AI_STREAM", switch)
            upstream.script, upstream.requests = list(script), []
            seen.append((chat(), upstream.requests))
        (want, asked), (got, asked_by_gateway) = seen
        assert got == want
        assert [r.pop("accept") for r in asked + asked_by_gateway] == [True] * len(asked) + [False] * len(asked_by_gateway)      # it was the gateway
        for r in asked + asked_by_gateway:
            r["messages"] = [m["role"] for m in r["body"].pop("messages")]                # the students' ids and the time differ
        assert [json.dumps(r, sort_keys=False) for r in map(ordered, asked_by_gateway)] == [json.dumps(r) for r in map(ordered, asked)]
        return want, asked
    return run


def ordered(upstream_request):
    """The order of the keys doesn't matter, except within the schema: OpenAI fills in the fields in that order."""
    return {**upstream_request, "body": dict(sorted(upstream_request["body"].items()))}


# --------------------------------------------------------------------------- the same as the SDK
@pytest.mark.parametrize("size", [1, 5, 10_000])
def test_a_reply_is_the_same_either_way(compare, size):
    seen, (asked,) = compare(reply(json.dumps(REPLY, ensure_ascii=size == 5), size=size))
    assert [name for name, _ in seen["events"]] == ["meta", "delta", "final"]
    assert seen["events"][1][1]["text"] == TEXT == seen["events"][2][1]["message"] == seen["stored"]["content"]
    assert seen["events"][2][1]["proposed_tasks"][0]["title"] == "Outline" and seen["stored"]["status"] == "complete"
    assert seen["metrics"] == [{"endpoint": "chat_stream", "status": "ok", "error_code": None, "model": "gpt-test-2026",
                                "prompt_tokens": 120, "completion_tokens": 34, "total_tokens": 154}]
    assert (asked["path"], asked["key"]) == ("/v1/chat/completions", f"Bearer {KEY}") and asked["body"]["stream"] is True
    schema = asked["body"]["response_format"]["json_schema"]
    assert schema["strict"] is True and list(schema["schema"]["properties"]) == list(ai.TerraReply.model_fields)


@pytest.mark.parametrize("script, code, status, partial, requests", [
    ([refuse(400)], "AI_BAD_REQUEST", "error", "", 1),
    ([refuse(401)], "AI_AUTH", "error", "", 1),
    ([refuse(403)], "AI_FORBIDDEN", "error", "", 1),
    ([refuse(404)], "AI_MODEL_NOT_FOUND", "error", "", 1),
    ([refuse(409)], "AI_ERROR", "error", "", 2),
    ([refuse(422)], "AI_ERROR", "error", "", 1),
    ([refuse(429)], "AI_RATE_LIMITED", "error", "", 2),
    ([refuse(429, retry_after="86400")], "AI_RATE_LIMITED", "error", "", 1),
    ([refuse(429, should_retry="false")], "AI_RATE_LIMITED", "error", "", 1),
    ([refuse(500, "<html>")], "AI_ERROR", "error", "", 2),
    ([refuse(503), refuse(401)], "AI_AUTH", "error", "", 2),
    ([hang_up], "AI_UNREACHABLE", "error", "", 2),
    ([reply("")], "AI_EMPTY", "error", "", 1),
    ([reply("I'd rather talk about it.")], "AI_ERROR", "error", "", 1),
    ([reply('{"message": "Only this"}')], "AI_ERROR", "partial", "Only this", 1),
    ([reply('{"message": "Start with', finish="length")], "AI_TRUNCATED", "partial", "Start with", 1),
    ([reply('{"message": "Start with', finish="content_filter")], "AI_CONTENT_FILTERED", "partial", "Start with", 1),
    ([stream(*text('{"message": "Start with'), {"error": {"message": "sk-test-very-secret"}})], "AI_ERROR", "partial", "Start with", 1),
    ([stream(*text('{"message": "Start with'), "{oops")], "AI_ERROR", "partial", "Start with", 1),
    ([stream(*text('{"message": "Start with'))], "AI_ERROR", "partial", "Start with", 1),
    ([stream(*text('{"message": "Start with'), hang_up)], "AI_UNREACHABLE", "partial", "Start with", 1),
], ids=["400", "401", "403", "404", "409", "422", "429", "429-tomorrow", "429-final", "500", "503-401", "hangs-up", "empty", "not-json", "wrong-schema",
        "too-long", "filtered", "error-half-way", "nonsense-half-way", "ends-half-way", "hangs-up-half-way"])
def test_a_failure_is_the_same_either_way(compare, script, code, status, partial, requests):
    seen, asked = compare(*script)
    name, error = seen["events"][-1]
    assert (name, error["code"], error["partial_text"], len(asked)) == ("error", code, partial, requests)
    assert seen["stored"]["status"] == status and seen["metrics"][0]["error_code"] == code and KEY not in json.dumps(seen)


def test_a_reply_without_any_content_is_empty(client, upstream, monkeypatch):
    monkeypatch.setenv("USE_GO_AI_STREAM", "1")          # the SDK trips over an assertion of its own here
    upstream.script = [stream("[DONE]")]
    assert parse_sse(client.post("/api/ai/chat/stream", json={"query": QUESTION}).get_data(as_text=True))[-1][1]["code"] == "AI_EMPTY"


def test_a_second_attempt_can_succeed_either_way(compare):
    seen, asked = compare(refuse(502, "<html>"), reply(json.dumps(REPLY), tokens=False))
    assert seen["events"][-1][0] == "final" and seen["events"][1][1]["text"] == TEXT and len(asked) == 2
    assert seen["metrics"][0]["status"] == "ok" and seen["metrics"][0]["total_tokens"] is None


def test_a_refusal_is_the_same_either_way(compare):
    seen, _asked = compare(stream(chunk(role="assistant", content=None, refusal=""), chunk(refusal="I can't "), chunk(refusal="help with that."), chunk("stop"), "[DONE]"))
    assert seen["events"][1] == ("refusal", {"text": "I can't help with that."}) and seen["events"][2][1]["refused"] is True
    assert seen["stored"]["status"] == "refused" and seen["stored"]["content"] == "I can't help with that."


@pytest.mark.parametrize("script, attempts", [([lambda h: h.connection.recv(1)], 2), ([stream(*text('{"message": "Start'), lambda h: h.connection.recv(1))], 1)],
                         ids=["at-first", "half-way"])
def test_silence_is_a_timeout_either_way(upstream, monkeypatch, script, attempts):
    client = OpenAI(api_key=KEY, timeout=0.3, max_retries=1)
    for switch in "0", "1":
        monkeypatch.setenv("USE_GO_AI_STREAM", switch)
        upstream.script, upstream.requests, got = list(script), [], ""
        with pytest.raises((APITimeoutError, httpx2.ReadTimeout)) as failure:
            with openai_client.chat_stream(client, "message", model="m", messages=[], response_format=ai.TerraReply) as events:
                for _kind, value in events:
                    got += value
        assert openai_client.map_exception(failure.value).code == "AI_TIMEOUT"
        assert (len(upstream.requests), got) == (attempts, "Start" if attempts == 1 else "")


def test_the_whole_conversation_arrives_either_way(upstream, monkeypatch):
    messages = [{"role": "system", "content": "Be brief."}, {"role": "user", "content": TEXT + "\x00\u2029\ud7ff</script>"}, {"role": "assistant", "content": '{"a": 1}'}]
    bodies = []
    for switch in "0", "1":
        monkeypatch.setenv("USE_GO_AI_STREAM", switch)
        upstream.script, upstream.requests = [reply(json.dumps(REPLY))], []
        with openai_client.chat_stream(openai_client.get_client(), "message", model="m", messages=messages, response_format=ai.TerraReply,
                                       stream_options={"include_usage": True}) as events:
            assert [value for kind, value in events if kind == "completion"][0].choices[0].message.parsed.message == TEXT
        bodies.append(upstream.requests[0]["body"])
    assert bodies[0] == bodies[1] and bodies[1]["messages"] == messages


@pytest.mark.parametrize("switch", ["0", "1"], ids=["sdk", "gateway"])
def test_pressing_stop_stops_openai(upstream, client, monkeypatch, switch):
    monkeypatch.setenv("USE_GO_AI_STREAM", switch)
    left = threading.Event()

    def until_the_other_side_closes(handler):
        handler.connection.settimeout(20)
        assert handler.connection.recv(1) == b""
        left.set()
    upstream.script = [stream(*text('{"message": "Start with the essay'), until_the_other_side_closes)]
    response = client.post("/api/ai/chat/stream", json={"query": QUESTION}, buffered=False)
    seen, thread = "", None
    for part in response.response:
        ((_name, data),) = parse_sse(part.decode())
        seen, thread = seen + data.get("text", ""), data.get("thread_id", thread)
        if seen == "Start with the essay":
            break
    assert not left.is_set()
    response.close()
    assert left.wait(20), "OpenAI went on writing for nobody"
    last = client.get(f"/api/ai/threads/{thread}/messages").get_json()["messages"][-1]
    assert (last["status"], last["content"]) == ("partial", "Start with the essay")


def test_many_students_at_once_get_their_own_reply(upstream, make_client, at_once, monkeypatch):
    monkeypatch.setenv("USE_GO_AI_STREAM", "1")

    def echo(handler):
        reply(json.dumps({**REPLY, "message": f"You asked: {handler.question}"}), size=2)(handler)
    upstream.script = [echo]
    students = [make_client() for _ in range(8)]

    def ask(student, n):
        events = parse_sse(student.post("/api/ai/chat/stream", json={"query": f"question {n}"}).get_data(as_text=True))
        return "".join(data["text"] for name, data in events if name == "delta")
    replies = at_once(*(lambda s=s, n=n: ask(s, n) for n, s in enumerate(students)))
    assert replies == [f"You asked: question {n}" for n in range(8)]


# --------------------------------------------------------------------------- when the gateway fails
@pytest.fixture
def ask(client, upstream, monkeypatch, caplog):
    """``ask(url)`` -> the events of a reply streamed by way of that sidecar, and what the client logged."""
    def run(url):
        monkeypatch.setenv("USE_GO_AI_STREAM", "1")
        monkeypatch.setenv("GO_ENGINE_URL", url)
        upstream.script, upstream.requests = [reply(json.dumps(REPLY))], []
        body = client.post("/api/ai/chat/stream", json={"query": QUESTION}).get_data(as_text=True)
        return body, [r.getMessage() for r in caplog.records if r.name == "syllabix.engine_client"]
    return run


def test_without_a_gateway_the_sdk_does_it(ask, upstream, engine_binary, tmp_path, monkeypatch):
    switched_off = Sidecar(engine_binary, f"unix://{tmp_path}/engine.sock")
    try:
        body, log = ask(switched_off.url)
        assert parse_sse(body)[-1][0] == "final" and log == ["Go engine refused /v1/ai/stream (404); using Python"]
    finally:
        switched_off.stop()
    body, log = ask(switched_off.url)                          # and now it isn't even running
    assert parse_sse(body)[-1][0] == "final" and len(log) == 2 and "using Python" in log[1]
    assert [r["accept"] for r in upstream.requests] == [True]
    monkeypatch.setattr(engine_client, "_open", None)          # would fail loudly if it were asked again right away
    body, log = ask(switched_off.url)
    assert parse_sse(body)[-1][0] == "final" and len(log) == 2


def test_a_gateway_that_dies_half_way_leaves_the_text_that_had_arrived(ask):
    def impostor(*events):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.end_headers()
            self.wfile.write("".join(events).encode())
        handler = type("Handler", (BaseHTTPRequestHandler,), {"do_POST": do_POST, "log_message": lambda *_a: None})
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
        return server
    for tail, logged in (("", 0), ("event: delta\ndata: {oops\n\n", 1)):
        server = impostor('event: waiting\ndata: {}\n\n', 'event: delta\ndata: {"text": "Start"}\n\n', tail)
        try:
            body, log = ask(f"http://127.0.0.1:{server.server_port}")
        finally:
            server.shutdown()
            server.server_close()
        assert ": waiting\n\n" in body and len(log) == logged       # it reveals a student who left; browsers ignore it
        name, error = parse_sse(body.replace(": waiting\n\n", ""))[-1]
        assert (name, error["code"], error["partial_text"]) == ("error", "AI_UNREACHABLE", "Start")


def test_the_gateway_checks_what_it_is_asked(gateway):
    auth = {"Authorization": f"Bearer {TOKEN}"}
    assert request(gateway.address, "GET", "/healthz")[1]["ai_stream"] is True
    assert request(gateway.address, "POST", "/v1/ai/stream", {"request": {}, "timeout_seconds": 5})[0] == 401
    for body in (b"{", {"request": []}, {"request": {}}, {"request": {}, "timeout_seconds": 0}):
        status, answer = request(gateway.address, "POST", "/v1/ai/stream", body, **auth)
        assert (status, answer["error"]["code"]) == (400, "BAD_REQUEST")


def test_the_key_never_travels_in_the_clear(engine_binary):
    with pytest.raises(AssertionError, match="must start with https"):
        Sidecar(engine_binary, "http://127.0.0.1:0", USE_GO_AI_STREAM="1", OPENAI_API_KEY=KEY, OPENAI_BASE_URL="http://example.com/v1")

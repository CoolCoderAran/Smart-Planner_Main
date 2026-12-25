"""One set of test doubles for every external boundary the backend talks to.

Replaces five hand-rolled OpenAI fakes (FakeClient/FakeCompletions/FakeStream, SeqClient, Fake,
FakeOpenAI/FakeCompletions) and two FakeResp classes that the old standalone scripts each
carried. Nothing here touches the network.
"""
import json
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

from pydantic_core import from_json


# ---------------------------------------------------------------------------
# OpenAI SDK (openai 3.x shapes): chat.completions.parse(...) and .stream(...)
# ---------------------------------------------------------------------------

def completion(parsed=None, refusal=None, usage=(120, 80), model="gpt-test", finish_reason="stop"):
    """A ParsedChatCompletion-shaped object. ``usage=None`` models a response without usage."""
    message = SimpleNamespace(parsed=parsed, refusal=refusal, content=None)
    return SimpleNamespace(
        choices=[SimpleNamespace(message=message, finish_reason=finish_reason)],
        usage=(SimpleNamespace(prompt_tokens=usage[0], completion_tokens=usage[1], total_tokens=sum(usage))
               if usage else None),
        model=model)


def delta(content):
    """A streamed ``content.delta`` event: a few more characters of the JSON reply."""
    return SimpleNamespace(type="content.delta", delta=content)


def refusal_delta(text):
    return SimpleNamespace(type="refusal.delta", delta=text, snapshot=text)


class FakeStream:
    def __init__(self, events, final):
        self._events, self._final = events, final

    def __iter__(self):
        content = ""
        for event in self._events:
            if isinstance(event, BaseException):
                raise event
            if event.type == "content.delta":
                content += event.delta
                # like the SDK: a string is missing from ``parsed`` until it is complete
                event.snapshot, event.parsed = content, from_json(content, allow_partial=True) if content.strip() else None
            yield event

    def get_final_completion(self):
        return self._final


class FakeOpenAI:
    """Stands in for ``openai.OpenAI``.

    ``replies`` are consumed one per ``parse()`` call and the last one repeats. Each reply is a
    completion object, a pydantic model (returned as ``message.parsed``) or an exception
    instance to raise. ``parse_fn(**kwargs)`` overrides all of that for dynamic replies.
    ``on_call`` runs at the moment of the "network" call (used to prove no DB connection is
    held while the model works). Every call's kwargs are recorded in ``calls``."""

    def __init__(self, *replies, stream_events=(), stream_final=None, on_call=None, parse_fn=None):
        self.replies = list(replies)
        self.stream_events = list(stream_events)
        self.stream_final = stream_final
        self.on_call = on_call
        self.parse_fn = parse_fn
        self.calls = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(parse=self._parse, stream=self._stream))

    def _next_reply(self):
        if not self.replies:
            return completion()
        return self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]

    def _parse(self, **kwargs):
        self.calls.append(kwargs)
        if self.on_call:
            self.on_call()
        if self.parse_fn:
            return self.parse_fn(**kwargs)
        reply = self._next_reply()
        if isinstance(reply, BaseException):
            raise reply
        if hasattr(reply, "choices"):
            return reply
        return completion(parsed=reply)

    @contextmanager
    def _stream(self, **kwargs):
        self.calls.append(kwargs)
        if self.on_call:
            self.on_call()
        yield FakeStream(self.stream_events, self.stream_final)


def openai_request(url="https://api.openai.com/v1/chat/completions"):
    """The httpx request object the OpenAI exception constructors need."""
    import httpx2 as httpx
    return httpx.Request("POST", url)


def parse_sse(body):
    """``event: x\\ndata: {...}\\n\\n`` chunks -> [(event, data)]."""
    events = []
    for chunk in body.strip().split("\n\n"):
        lines = dict(line.split(": ", 1) for line in chunk.splitlines() if ": " in line)
        events.append((lines["event"], json.loads(lines["data"])))
    return events


# ---------------------------------------------------------------------------
# HTTP responses (calendar providers, Google sign-in token endpoint)
# ---------------------------------------------------------------------------

class FakeResp:
    def __init__(self, status=200, body=None, headers=None, content=None, text=None):
        self.status_code, self._body = status, body
        self.headers = headers or {}
        self.content = content if content is not None else (json.dumps(body).encode() if body is not None else b"")
        self.text = text if text is not None else self.content.decode("utf-8", "replace")

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body

    def iter_content(self, chunk_size=65536):
        for i in range(0, len(self.content), chunk_size):
            yield self.content[i:i + chunk_size]


# ---------------------------------------------------------------------------
# Resend (transactional mail + contacts)
# ---------------------------------------------------------------------------

class FakeResend:
    """Records sends and contact changes. ``gate`` (a threading.Event) lets a test hold a send
    open to prove the request that queued it has already returned (no wall-clock sleeps)."""

    def __init__(self):
        self.emails, self.contacts, self.updates, self.removed = [], [], [], []
        self.fail = False
        self.gate = None

    def install(self, monkeypatch):
        import resend
        monkeypatch.setattr(resend.Emails, "send", staticmethod(self.send))
        monkeypatch.setattr(resend.Contacts, "create", staticmethod(self.create_contact))
        monkeypatch.setattr(resend.Contacts, "update", staticmethod(self.update_contact))
        monkeypatch.setattr(resend.Contacts, "remove", staticmethod(self.remove_contact))
        return self

    def hold(self):
        self.gate = threading.Event()
        return self.gate

    def send(self, payload):
        if self.gate is not None:
            self.gate.wait(10)
        if self.fail:
            raise RuntimeError("resend is down")
        self.emails.append(payload)
        return {"id": "e1"}

    def create_contact(self, payload):
        if self.fail:
            raise RuntimeError("resend is down")
        self.contacts.append(payload)
        return {"id": "c1"}

    def update_contact(self, payload):
        self.updates.append(payload)
        return {"id": "c1"}

    def remove_contact(self, **kw):
        if self.fail:
            raise RuntimeError("resend is down")
        self.removed.append(kw)
        return {"deleted": True}

    def clear(self):
        for bucket in (self.emails, self.contacts, self.updates, self.removed):
            bucket.clear()


def openai_error(kind):
    """A real openai SDK exception of the given kind, as the SDK would raise it."""
    import httpx2 as httpx
    import openai
    request = openai_request()

    def response(code):
        return httpx.Response(code, request=request)
    makers = {
        "timeout": lambda: openai.APITimeoutError(request=request),
        "connection": lambda: openai.APIConnectionError(request=request),
        "stalled": lambda: httpx.ReadTimeout("timed out"),           # half-way through a stream these two come unwrapped
        "cut off": lambda: httpx.ReadError("Connection reset by peer"),
        "rate_limit": lambda: openai.RateLimitError("slow down", response=response(429), body=None),
        "auth": lambda: openai.AuthenticationError("bad key", response=response(401), body=None),
        "permission": lambda: openai.PermissionDeniedError("nope", response=response(403), body=None),
        "not_found": lambda: openai.NotFoundError("no such model", response=response(404), body=None),
        "bad_request": lambda: openai.BadRequestError("bad", response=response(400), body=None),
        "server": lambda: openai.InternalServerError("boom", response=response(500), body=None),
        "content_filter": lambda: openai.ContentFilterFinishReasonError(),
        "truncated": lambda: openai.LengthFinishReasonError(completion=completion()),
        "invalid_json": lambda: __import__("json").JSONDecodeError("Expecting value", "{not json", 1),
    }
    return makers[kind]()


# ---------------------------------------------------------------------------
# AssemblyAI's Dictation API: a real little web server, so that the request itself is checked, byte by byte
# ---------------------------------------------------------------------------

class FakeAssemblyAI:
    """Built after their Python SDK 1.12.1 and their documentation. It takes what the real one takes and turns down the rest in the
    same words: the bare key (no "Bearer"), first the settings with no unknown name among them, then the audio, two minutes at most.

    ``answers`` are given one after the other, the last one again and again. A text is what the student meant to say; a dict changes
    the usual answer; (status, body) or (status, body, headers) is an error; a function gets the request and returns one of these.
    ``heard`` is what came in."""

    SETTINGS = {"sample_rate", "channels", "language_codes", "stt_prompt", "keyterms_prompt", "llm_instruction", "llm", "rewrite_mode"}

    def __init__(self, *answers, key="aai-test-key"):
        self.key, self.answers, self.heard = key, list(answers) or ["Plan my week."], []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                status, answer, *more = fake._answer(self.path, self.headers, self.rfile.read(int(self.headers["Content-Length"])))
                data = answer if isinstance(answer, bytes) else json.dumps(answer).encode()
                self.send_response(status)
                for name, value in {"Content-Length": len(data), **(more[0] if more else {})}.items():
                    self.send_header(name, str(value))
                self.end_headers()
                try:
                    self.wfile.write(data)
                except OSError:             # the one who asked has given up
                    pass

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.address = f"http://127.0.0.1:{self.server.server_port}/v1/transcribe/live"
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    @staticmethod
    def problem(status, title, detail):
        return status, {"status": status, "title": title, "detail": detail}

    def _answer(self, path, headers, body):
        if path != "/v1/transcribe/live":
            return self.problem(404, "Not Found", "Not Found")
        if headers["Authorization"] != self.key:
            return self.problem(401, "Unauthorized", "Invalid API key" if headers["Authorization"] else "Missing Authorization header")
        boundary = b"--" + headers["Content-Type"].partition("boundary=")[2].encode()
        parts = [part[2:-2].partition(b"\r\n\r\n") for part in body.split(boundary)[1:-1]]
        if len(parts) != 2 or b'name="config"' not in parts[0][0] or b'name="audio"; filename=' not in parts[1][0]:
            return self.problem(400, "Bad Request", "config has to come before audio")
        settings, audio = json.loads(parts[0][2]), parts[1][2]
        if set(settings) - self.SETTINGS or settings.get("rewrite_mode", "fast") not in ("fast", "smart") or len(settings.get("llm_instruction", "")) > 2048:
            return self.problem(400, "Invalid Config", "config does not validate")
        if not parts[1][0].endswith(b"Content-Type: audio/pcm"):
            return self.problem(415, "Unsupported Media Type", "this stand-in only takes audio/pcm")
        if not {"sample_rate", "channels"} <= set(settings):
            return self.problem(400, "Bad Audio", "PCM needs sample_rate and channels")
        seconds = len(audio) / 2 / settings["channels"] / settings["sample_rate"]
        if not 0.08 <= seconds <= 120:
            return self.problem(413, "Audio Too Large", "120 s") if seconds > 120 else self.problem(400, "Audio Too Short", "80 ms")
        heard = SimpleNamespace(settings=settings, audio=audio, seconds=seconds, headers=dict(headers), body=body)
        self.heard.append(heard)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if callable(answer):
            answer = answer(heard)
        if isinstance(answer, tuple):
            return answer
        usual = {"text": "um plan my my week", "llm_response": "Plan my week.", "llm_error": None, "words": [], "confidence": 0.97,
                 "audio_duration_ms": int(seconds * 1000), "session_id": "11111111-2222-3333-4444-555555555555", "request_time_ms": 900.0}
        return 200, {**usual, **(answer if isinstance(answer, dict) else {"llm_response": answer})}
